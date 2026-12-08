"""Tests for ProjectManager macro event handlers."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro
    from griptape_nodes.common.project_templates.loader import ProjectOverlayData
    from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath, ResolvedProjectPath
    from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure
    from griptape_nodes.retained_mode.managers.context_manager import ContextManager

from griptape_nodes.common import macro_parser
from griptape_nodes.common.macro_parser import MacroMatchFailureReason
from griptape_nodes.common.project_templates import (
    DEFAULT_PROJECT_TEMPLATE,
    ProjectValidationInfo,
    ProjectValidationStatus,
)
from griptape_nodes.files.path_utils import canonicalize_for_identity, resolve_path_safely
from griptape_nodes.node_library.workflow_registry import WorkflowMetadata
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.project_events import (
    AttemptMapAbsolutePathToProjectRequest,
    AttemptMapAbsolutePathToProjectResultSuccess,
    AttemptMatchPathAgainstMacroRequest,
    AttemptMatchPathAgainstMacroResultFailure,
    AttemptMatchPathAgainstMacroResultSuccess,
    GetAllSituationsForProjectRequest,
    GetAllSituationsForProjectResultFailure,
    GetAllSituationsForProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultFailure,
    GetPathForMacroResultSuccess,
    GetSituationRequest,
    GetSituationResultFailure,
    GetSituationResultSuccess,
    GetStateForMacroRequest,
    GetStateForMacroResultFailure,
    GetStateForMacroResultSuccess,
    PathResolutionFailureReason,
)
from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
from griptape_nodes.retained_mode.managers.project_manager import PROJECTS_TO_REGISTER_KEY, ProjectInfo, ProjectManager
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from griptape_nodes.utils.file_utils import DEFAULT_MAX_SEARCH_DEPTH

# Workflow ids another engine minted, in the registry's form.
_PEER_WORKFLOW_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
_OTHER_PEER_WORKFLOW_ID = "1f2e3d4c5b6a79808f9e8d7c6b5a4f3e"


def _file_path(context_manager: ContextManager) -> str | None:
    """The current workflow's file path, or None while it is unsaved."""
    absolute_path = context_manager.get_current_workflow().absolute_path
    if absolute_path is None:
        return None
    return str(absolute_path)


_HANDED_WORKFLOW_ID = "0000000000000000000000000000a001"
_HANDED_WORKFLOW = WorkflowRuntime(_HANDED_WORKFLOW_ID, engine=MagicMock())


def _engine_with_nothing_open(project_manager: ProjectManager) -> MagicMock:
    """Give `project_manager` a stand-in engine with no workflow open, and return it."""
    engine = MagicMock()
    engine.only_open_workflow_or_none.return_value = None
    project_manager._engine = engine
    return engine


def _hand_workflow(
    project_manager: ProjectManager,
    *,
    name: str = "my_workflow",
    file_path: str | Path | None = None,
    working_directory: str | None = None,
) -> WorkflowRuntime:
    """Register one workflow on a stand-in engine for `project_manager`, and return its runtime.

    The runtime is what dispatch hands an OPTIONAL_WORKFLOW handler; its paths resolve through its
    registry entry, by id.
    """
    absolute_path = None
    if file_path is not None:
        absolute_path = Path(file_path)
    entry = MagicMock(workflow_id=_HANDED_WORKFLOW_ID, absolute_path=absolute_path, working_directory=working_directory)
    entry.name = name
    engine = _engine_with_nothing_open(project_manager)
    engine.workflow_registry.get.side_effect = {_HANDED_WORKFLOW_ID: entry}.__getitem__
    return WorkflowRuntime(_HANDED_WORKFLOW_ID, engine=MagicMock())


def _stub_config_for_listing(mock_config: Mock, *, global_workspace: str = "/global/ws") -> None:
    """Give a Mock ConfigManager the minimum behavior ListProjectTemplatesRequest needs.

    The listing reports each entry's effective workspace_dir and libraries_root, which runs the real
    workspace and libraries ladders. These stubs stand in for a machine with nothing configured: no
    registered projects, no project_workspaces overrides, no adjacent project configs -- so every
    project lands on the global workspace and its libraries directly under it. Tests that care about
    those inputs model them instead (see TestResolveWorkspaceDirForProjectId._build_pm).

    `default_libraries_root` runs the REAL ConfigManager formula so a test asserting where libraries
    land is not asserting against a re-implementation of the math.
    """
    stubbed_values = {
        PROJECTS_TO_REGISTER_KEY: [],
        "project_workspaces": {},
        "workspace_directory": global_workspace,
    }

    def fake_get(key: str, **kwargs: Any) -> Any:
        if key in stubbed_values:
            return stubbed_values[key]
        return kwargs.get("default")

    mock_config.get_config_value.side_effect = fake_get
    mock_config.read_env_config.return_value = {}
    mock_config.read_config_file.return_value = {}
    mock_config.compute_project_provisioning_config.return_value = {}
    mock_config.configured_global_workspace_path.return_value = Path(global_workspace).expanduser().resolve()
    mock_config.workspace_path = Path(global_workspace).expanduser().resolve()
    mock_config.default_libraries_root.side_effect = partial(ConfigManager.default_libraries_root, mock_config)


def _line_of(yaml_text: str, needle: str) -> int:
    """Return the 1-indexed line of the first line containing `needle`.

    Validation problems carry the line an editor should jump to. Searching the fixture for the
    offending text keeps that assertion meaningful when a fixture gains or loses a line, instead of
    pinning a bare number that has to be recounted by hand.
    """
    for line_number, line in enumerate(yaml_text.splitlines(), start=1):
        if needle in line:
            return line_number
    msg = f"'{needle}' does not appear in the fixture YAML"
    raise AssertionError(msg)


def _without_seed(pm: ProjectManager) -> ProjectManager:
    """Give `pm` no seed project.

    A fixture that answers every config key with one value cannot say "no project_file", so it
    models a machine with no seed directly.
    """
    pm._seed_project_file_path = Mock(return_value=None)  # type: ignore[method-assign]
    return pm


@pytest.fixture
def project_manager() -> ProjectManager:
    """Create a ProjectManager instance for testing."""
    mock_config = Mock()
    mock_secrets = Mock()
    mock_event_manager = Mock()
    return ProjectManager(mock_event_manager, mock_config, mock_secrets)


@pytest.fixture
def project_manager_with_template() -> ProjectManager:
    """Create a ProjectManager with system defaults loaded."""
    mock_config = Mock()
    mock_config.workspace_path = Path("/workspace")
    mock_secrets = Mock()
    mock_event_manager = Mock()
    pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

    project_path = Path("/test/project.yml")
    project_id = str(project_path)

    # Parse macros first
    validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
    situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
    directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

    # Create ProjectInfo with fully populated caches
    project_info = ProjectInfo(
        project_id=project_id,
        project_file_path=project_path,
        project_base_dir=project_path.parent,
        template=DEFAULT_PROJECT_TEMPLATE,
        validation=validation,
        parsed_situation_schemas=situation_schemas,
        parsed_directory_schemas=directory_schemas,
    )

    # Set up new consolidated dict
    pm._successfully_loaded_project_templates[project_id] = project_info
    pm._current_project_id = project_id

    return pm


@pytest.fixture
def project_manager_with_empty_config() -> ProjectManager:
    """Provide empty configuration with authorization allowed and async event broadcasting."""
    mock_event_manager = Mock()
    mock_event_manager.evaluate_authorization_checkpoint.return_value = None
    mock_event_manager.abroadcast_app_event = AsyncMock()
    mock_config_manager = Mock()
    mock_config_manager.project_config = {}
    mock_config_manager.env_config = {}
    mock_config_manager.merged_config = {}
    mock_config_manager.get_config_value.return_value = {}
    return ProjectManager(mock_event_manager, mock_config_manager, Mock())


@pytest.fixture
def project_manager_with_empty_project_list() -> ProjectManager:
    """Provide empty configuration layers and no registered projects."""
    mock_event_manager = Mock()
    mock_config_manager = Mock()
    mock_config_manager.project_config = {}
    mock_config_manager.env_config = {}
    mock_config_manager.merged_config = {}
    mock_config_manager.get_config_value.return_value = []
    return _without_seed(ProjectManager(mock_event_manager, mock_config_manager, Mock()))


@pytest.fixture
def project_manager_with_workspace(tmp_path: Path) -> ProjectManager:
    """Provide a temporary workspace with no registered projects or file configuration."""
    mock_event_manager = Mock()
    mock_config_manager = Mock()
    mock_config_manager.project_config = {}
    mock_config_manager.env_config = {}
    mock_config_manager.merged_config = {}
    mock_config_manager.get_config_value.return_value = []
    mock_config_manager.read_config_file_value.return_value = None
    mock_config_manager.workspace_path = tmp_path
    return ProjectManager(mock_event_manager, mock_config_manager, Mock())


class TestProjectManagerMacroHandlers:
    """Test ProjectManager macro-related event handlers."""

    def test_match_path_against_macro_success(self, project_manager: ProjectManager) -> None:
        """Test AttemptMatchPathAgainstMacro successfully matches path."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{inputs}/{file_name}.{ext}")

        request = AttemptMatchPathAgainstMacroRequest(
            parsed_macro=parsed_macro,
            file_path="inputs/render.png",
            known_variables={"inputs": "inputs"},
        )

        result = project_manager.on_match_path_against_macro_request(request)

        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is None
        assert result.extracted_variables == {"inputs": "inputs", "file_name": "render", "ext": "png"}

    def test_match_path_mismatch(self, project_manager: ProjectManager) -> None:
        """Test that AttemptMatchPathAgainstMacro returns success with match_failure when path doesn't match."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        known_vars: dict[str, str | int] = {"inputs": "outputs", "ext": "png"}
        parsed_macro = ParsedMacro("{inputs}/{file_name}.{ext}")

        request = AttemptMatchPathAgainstMacroRequest(
            parsed_macro=parsed_macro,
            file_path="wrong_folder/render.png",
            known_variables=known_vars,
        )

        result = project_manager.on_match_path_against_macro_request(request)

        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is not None
        assert result.extracted_variables is None
        assert result.match_failure.failure_reason == MacroMatchFailureReason.STATIC_TEXT_MISMATCH
        assert result.match_failure.known_variables_used == known_vars

    def test_match_path_empty_known_variables(self, project_manager: ProjectManager) -> None:
        """Test AttemptMatchPathAgainstMacro with empty known_variables."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{file_name}")

        request = AttemptMatchPathAgainstMacroRequest(
            parsed_macro=parsed_macro,
            file_path="test.txt",
            known_variables={},
        )

        result = project_manager.on_match_path_against_macro_request(request)

        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is None
        assert result.extracted_variables == {"file_name": "test.txt"}

    def test_match_path_auto_resolve_off_treats_builtins_as_unknowns(self, project_manager: ProjectManager) -> None:
        """Default ``auto_resolve_builtins=False`` keeps the handler from anchoring builtins.

        ``extract_variables`` is greedy: without an anchor value for
        ``workspace_dir``, the matcher consumes it as the empty string and
        ``file_name_base`` absorbs the entire leading path. The whole-string
        match technically "succeeds", but the resulting dict is structurally
        wrong — the workspace boundary was lost. This is precisely why
        workflow_manager opts into auto-resolution, and why the default has
        to leave existing callers' strict contract untouched.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{workspace_dir}/{file_name_base}.{file_extension}")

        request = AttemptMatchPathAgainstMacroRequest(
            parsed_macro=parsed_macro,
            file_path="/projects/demo/my_workflow.py",
            known_variables={},
            # auto_resolve_builtins defaults to False — handler must NOT inject builtins.
        )

        result = project_manager.on_match_path_against_macro_request(request)

        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is None
        # Greedy match with no workspace anchor: workspace_dir defaults to empty,
        # file_name_base absorbs the leading path. Documents the wrong-but-syntactically-valid
        # extraction that the auto-resolve flag exists to prevent.
        assert result.extracted_variables == {
            "workspace_dir": "",
            "file_name_base": "projects/demo/my_workflow",
            "file_extension": "py",
        }

    def test_match_path_auto_resolve_on_supplies_builtin_anchors(self, engine: Engine, tmp_path: Path) -> None:
        """``auto_resolve_builtins=True`` lets the handler resolve ``{workspace_dir}`` itself.

        Drives the handler through ``handle_request`` against a real loaded project
        so the builtin resolver can actually return a workspace value. Without the
        flag, this same macro/path pair fails (see ``test_match_path_auto_resolve_off``);
        with it, the handler injects ``workspace_dir`` and the match succeeds.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            SetCurrentProjectRequest,
        )

        workspace = tmp_path.resolve()
        original_workspace = engine.config_manager.workspace_path
        project_yml = workspace / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        # SetCurrentProjectRequest re-derives workspace_path; force it back.
        engine.config_manager.workspace_path = workspace

        try:
            # Macro templates use forward-slash separators (the cross-platform
            # convention). On Windows the OS-native absolute path comes back
            # with backslashes; normalize to POSIX so the static-text
            # comparison between `{workspace_dir}` and the next segment lines
            # up regardless of OS. The match handler POSIX-normalizes its
            # auto-resolved directory builtins, so both sides agree on
            # separator without the caller having to inject workspace_dir.
            parsed_macro = ParsedMacro("{workspace_dir}/{file_name_base}.{file_extension}")
            absolute_path = (workspace / "my_workflow.py").as_posix()

            request = AttemptMatchPathAgainstMacroRequest(
                parsed_macro=parsed_macro,
                file_path=absolute_path,
                known_variables={},
                auto_resolve_builtins=True,
            )

            result = engine.handle_request(request)

            assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
            assert result.match_failure is None
            assert result.extracted_variables is not None
            assert result.extracted_variables.get("file_name_base") == "my_workflow"
            assert result.extracted_variables.get("file_extension") == "py"
            # workspace_dir was supplied by the handler — auto-resolution made the match possible.
            assert "workspace_dir" in result.extracted_variables
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace

    def test_match_path_auto_resolve_rejects_conflicting_caller_override(self, engine: Engine, tmp_path: Path) -> None:
        """Caller-supplied builtin overrides that disagree with the project are rejected.

        Pins the shared "no silent override of builtins" policy: every handler
        that mixes user-supplied variables with project-derived builtins refuses
        to let the caller silently shadow the builtin. The match handler hits the
        same conflict-detection helper as ``GetPathForMacroRequest`` and
        ``GetStateForMacroRequest``, so the rejection shape is consistent across
        the public API surface.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import (
            AttemptMatchPathAgainstMacroResultFailure,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            SetCurrentProjectRequest,
        )

        workspace = tmp_path.resolve()
        original_workspace = engine.config_manager.workspace_path
        project_yml = workspace / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))
        engine.config_manager.workspace_path = workspace

        try:
            # Caller asserts workspace_dir is "/elsewhere" — different from the real workspace.
            # Under the unified policy this is a contract violation, not a silent override.
            parsed_macro = ParsedMacro("{workspace_dir}/{file_name_base}.{file_extension}")
            request = AttemptMatchPathAgainstMacroRequest(
                parsed_macro=parsed_macro,
                file_path="/elsewhere/my_workflow.py",
                known_variables={"workspace_dir": "/elsewhere"},
                auto_resolve_builtins=True,
            )

            result = engine.handle_request(request)

            # Hard failure (not a match-failure result_success): caller violated
            # the "no override of builtins" contract that all macro handlers share.
            assert isinstance(result, AttemptMatchPathAgainstMacroResultFailure)
            assert "workspace_dir" in str(result.result_details)
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace

    def test_match_path_auto_resolve_supplies_non_directory_builtin_verbatim(
        self,
        project_manager: ProjectManager,
        tmp_path: Path,
    ) -> None:
        """Auto-resolved non-directory builtins pass through without POSIX normalization.

        ``on_attempt_match_path_against_macro_request`` POSIX-normalizes
        auto-resolved *directory* builtins so reverse-match works on Windows
        (macros use forward-slash separators). Non-directory builtins like
        ``workflow_name`` are just strings; the normalization loop gates on
        ``builtin_info.is_directory`` and skips them, so their value reaches
        the extractor verbatim.

        Existing coverage exercises directory builtins only
        (``test_match_path_auto_resolve_on_supplies_builtin_anchors``,
        ``test_match_path_auto_resolve_rejects_conflicting_caller_override``).
        This test locks the non-directory branch — a future "always
        normalize" simplification would silently corrupt workflow names.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates.validation import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            DEFAULT_PROJECT_TEMPLATE as DEFAULT_TEMPLATE_FROM_MODULE,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            ProjectInfo,
        )

        # A current workflow named `My Cool Workflow` — the space is deliberate:
        # a POSIX-normalization pass would leave the space alone, but if a future
        # refactor pushed non-directory builtins through `Path(...).as_posix()`
        # by mistake, backslash handling could mangle the value. Distinctive
        # enough to catch that class of regression.
        mock_context_manager = Mock()
        mock_context_manager.has_current_workflow.return_value = True
        mock_context_manager.get_current_workflow_name.return_value = "My Cool Workflow"
        project_manager._engine = MagicMock()
        project_manager._engine.only_open_workflow_or_none.return_value = None
        project_manager._engine.context_manager = mock_context_manager

        cast("Mock", project_manager._config_manager).workspace_path = tmp_path.resolve()

        # Register a synthetic project so `on_get_current_project_request` succeeds
        # and the auto-resolve branch actually runs.
        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            template=DEFAULT_TEMPLATE_FROM_MODULE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            project_file_path=tmp_path / "synthetic.yml",
            project_base_dir=tmp_path,
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )
        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY

        parsed_macro = ParsedMacro("{workflow_name}/render.png")
        request = AttemptMatchPathAgainstMacroRequest(
            parsed_macro=parsed_macro,
            file_path="My Cool Workflow/render.png",
            known_variables={},
            auto_resolve_builtins=True,
        )

        result = project_manager.on_match_path_against_macro_request(request)

        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is None
        assert result.extracted_variables is not None
        # workflow_name was supplied by auto-resolve AND passed through unchanged —
        # the POSIX-normalization loop's `is_directory` gate skipped it.
        assert result.extracted_variables["workflow_name"] == "My Cool Workflow"

    def test_resolve_builtins_into_bag_flags_directory_path_conflict(
        self, project_manager: ProjectManager, tmp_path: Path
    ) -> None:
        """Directory builtins compare via ``resolve_path_safely``; disagreeing paths conflict.

        Companion to
        ``test_resolve_builtins_into_bag_flags_non_directory_string_conflict``
        below. Directory builtins (``workspace_dir``, ``project_dir``, …) run
        both sides through ``resolve_path_safely`` before comparing, so
        different spellings of the same path don't false-alarm. This test
        pins the branch where the paths are genuinely different, which the
        rule *must* catch.

        Currently this branch is only hit transitively via
        ``test_match_path_auto_resolve_rejects_conflicting_caller_override``;
        the direct-unit test locks it against a "just use string compare for
        everything" simplification.
        """
        from griptape_nodes.common.project_templates.validation import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            DEFAULT_PROJECT_TEMPLATE as DEFAULT_TEMPLATE_FROM_MODULE,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            ProjectInfo,
        )

        # The resolved builtin for `workspace_dir` is a real path so the
        # `resolve_path_safely` comparison has something concrete to work with.
        cast("Mock", project_manager._config_manager).workspace_path = tmp_path.resolve()

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            template=DEFAULT_TEMPLATE_FROM_MODULE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            project_file_path=tmp_path / "synthetic.yml",
            project_base_dir=tmp_path,
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )

        # Caller asserts a directory that isn't the workspace.
        bag = cast("dict[str, Any]", {"workspace_dir": "/completely/different/path"})
        result = project_manager._resolve_builtins_into_bag(bag, ["workspace_dir"], project_info, None)

        # `resolve_path_safely` normalizes both sides and picks up the disagreement.
        assert "workspace_dir" in result.conflicts
        assert result.unavailable == {}

    def test_resolve_builtins_into_bag_records_unavailable_when_no_workflow(
        self,
        project_manager: ProjectManager,
        tmp_path: Path,
    ) -> None:
        """Builtins whose resolver raises are recorded in ``unavailable``, not treated as conflicts.

        ``_get_builtin_variable_value`` raises ``RuntimeError('No current
        workflow')`` for ``workflow_name`` / ``workflow_dir`` when no
        workflow context is active. The helper must catch that and add the
        name to ``unavailable`` (with the exception attached) so callers can
        report the missing precondition. Currently this branch is untested.
        """
        from griptape_nodes.common.project_templates.validation import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            DEFAULT_PROJECT_TEMPLATE as DEFAULT_TEMPLATE_FROM_MODULE,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            ProjectInfo,
        )

        # No current workflow → workflow_name / workflow_dir resolvers raise RuntimeError.
        mock_context_manager = Mock()
        mock_context_manager.has_current_workflow.return_value = False
        project_manager._engine = MagicMock()
        project_manager._engine.only_open_workflow_or_none.return_value = None
        project_manager._engine.context_manager = mock_context_manager

        cast("Mock", project_manager._config_manager).workspace_path = tmp_path.resolve()

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            template=DEFAULT_TEMPLATE_FROM_MODULE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            project_file_path=tmp_path / "synthetic.yml",
            project_base_dir=tmp_path,
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )

        bag = cast("dict[str, Any]", {})
        result = project_manager._resolve_builtins_into_bag(
            bag, ["workflow_name", "workflow_dir", "workspace_dir"], project_info, None
        )

        # workflow_* resolvers both raised — recorded as unavailable with the exception attached.
        assert "workflow_name" in result.unavailable
        assert "workflow_dir" in result.unavailable
        assert isinstance(result.unavailable["workflow_name"], RuntimeError)
        assert "the request has no workflow" in str(result.unavailable["workflow_name"])
        # workspace_dir resolves fine → not in unavailable, and injected into the bag.
        assert "workspace_dir" not in result.unavailable
        assert bag["workspace_dir"] == str(tmp_path.resolve())
        # Unavailable is not a conflict — callers distinguish the two.
        assert result.conflicts == set()

    def test_resolve_builtins_into_bag_flags_non_directory_string_conflict(
        self, project_manager: ProjectManager, tmp_path: Path
    ) -> None:
        """Non-directory builtins compare as strings; mismatched values are flagged as conflicts.

        Directory builtins (``workspace_dir`` etc.) compare via
        ``resolve_path_safely`` so two spellings of the same path don't
        false-alarm; non-directory builtins (``workflow_name``,
        ``project_name``, etc.) compare verbatim. Pins the string-compare
        branch of ``_resolve_builtins_into_bag``: a caller-supplied
        ``static_files_dir`` that disagrees with the resolved value
        is reported as a conflict.
        """
        from griptape_nodes.common.project_templates.validation import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            DEFAULT_PROJECT_TEMPLATE as DEFAULT_TEMPLATE_FROM_MODULE,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            ProjectInfo,
        )

        # The mock config from the fixture returns a Mock for any config key —
        # we need a concrete string so the conflict comparison is meaningful.
        cast("Mock", project_manager._config_manager).get_config_value.return_value = "staticfiles"

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            template=DEFAULT_TEMPLATE_FROM_MODULE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            project_file_path=tmp_path / "synthetic.yml",
            project_base_dir=tmp_path,
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )

        # Caller asserts a value that disagrees with the resolved builtin.
        bag = cast("dict[str, Any]", {"static_files_dir": "user-overridden-value"})
        result = project_manager._resolve_builtins_into_bag(bag, ["static_files_dir"], project_info, None)

        # String compare picked up the disagreement → conflict recorded.
        assert "static_files_dir" in result.conflicts
        # No values were available beyond what was supplied / the unresolved branch.
        assert result.unavailable == {}


class TestProjectManagerInitialization:
    """Test ProjectManager initialization and state."""

    def test_project_manager_initializes_with_system_defaults(self) -> None:
        """System defaults loaded eagerly in __init__.

        Project-aware requests must work before AppInitializationComplete fires
        because CLI workflow scripts construct nodes at module import time,
        before the event is broadcast.
        """
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()

        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        assert pm._registered_template_status == {}
        assert pm._current_project_id == SYSTEM_DEFAULTS_KEY
        assert SYSTEM_DEFAULTS_KEY in pm._successfully_loaded_project_templates

    def test_project_manager_stores_manager_references(self) -> None:
        """Test ProjectManager stores config and secrets manager references."""
        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()

        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        assert pm._config_manager is mock_config
        assert pm._secrets_manager is mock_secrets


class TestProjectManagerBuiltinVariables:
    """Test ProjectManager builtin variable resolution."""

    def test_builtin_project_dir_resolves_correctly(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {project_dir} builtin resolves to project_path.parent."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{project_dir}/output.txt")

        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/test/output.txt")

    def test_builtin_workspace_dir_resolves_correctly(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {workspace_dir} builtin resolves from ConfigManager."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        parsed_macro = ParsedMacro("{workspace_dir}/output.txt")

        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/output.txt")

    def test_builtin_workflow_name_resolves_correctly(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {workflow_name} builtin resolves from ContextManager."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        workflow = _hand_workflow(project_manager_with_template)

        parsed_macro = ParsedMacro("{workflow_name}_output.txt")

        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request, workflow)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("my_workflow_output.txt")

    def test_builtin_workflow_name_no_current_workflow(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {workflow_name} fails when the request has no workflow."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        _engine_with_nothing_open(project_manager_with_template)

        parsed_macro = ParsedMacro("{workflow_name}_output.txt")

        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "the request has no workflow" in str(result.result_details)

    def test_builtin_project_name_not_implemented(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {project_name} raises NotImplementedError."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{project_name}/output.txt")

        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "project_name not yet implemented" in str(result.result_details)

    @staticmethod
    def _worker_context_manager(workspace: Path) -> ContextManager:
        """A worker engine's ContextManager, with nothing open and no orchestrator workflow adopted."""
        engine = Engine()
        engine.config_manager.workspace_path = workspace
        return engine.context_manager

    @staticmethod
    @contextmanager
    def _running_in(
        context_manager: ContextManager,
        workflow_id: str | None,
        name: str | None,
        file_path: str | None,
        working_directory: str | None,
    ) -> Iterator[None]:
        """Adopt the orchestrator's workflow and run in it for the block, as a worker's node does."""
        workflow = context_manager.adopt_orchestrator_workflow(workflow_id, name, file_path, working_directory)
        with context_manager.engine.run_in_worker_workflow(workflow):
            yield

    @staticmethod
    def _workflow_file(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# stub")
        return path

    def test_the_orchestrators_workflow_resolves_its_folder_on_the_worker(
        self,
        project_manager_with_template: ProjectManager,
        tmp_path: Path,
    ) -> None:
        """While a worker runs the orchestrator's node, workflow builtins resolve through the NORMAL path.

        Outside it, a worker's resolver raises, the optional `{workflow_dir?:/}` in the default
        `{outputs}` template swallows it, and the path degrades to workspace-relative -- so the
        worker writes where the orchestrator does not read, with no error at the divergence.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro

        show_folder = tmp_path / "orchestrator" / "shows" / "my_show"
        workflow_file = self._workflow_file(show_folder / "my_show.py")
        context_manager = self._worker_context_manager(show_folder)
        project_manager_with_template._engine = context_manager.engine

        dir_request = GetPathForMacroRequest(parsed_macro=ParsedMacro("{workflow_dir}/output.txt"), variables={})
        name_request = GetPathForMacroRequest(parsed_macro=ParsedMacro("{workflow_name}.txt"), variables={})

        # Outside the node: the folder is unresolvable, which is what silently degrades the path.
        assert not isinstance(
            project_manager_with_template.on_get_path_for_macro_request(dir_request),
            GetPathForMacroResultSuccess,
        )

        with self._running_in(context_manager, "show-id", "my_show", str(workflow_file), None):
            # Dispatch hands a node's request the worker runtime its node runs bound to.
            worker_workflow = context_manager.engine.current_workflow()
            resolved_dir = project_manager_with_template.on_get_path_for_macro_request(dir_request, worker_workflow)
            resolved_name = project_manager_with_template.on_get_path_for_macro_request(name_request, worker_workflow)

        assert isinstance(resolved_dir, GetPathForMacroResultSuccess)
        assert resolved_dir.resolved_path == show_folder / "output.txt"
        # workflow_name is the same defect, fixed by the same adoption rather than a second handoff.
        assert isinstance(resolved_name, GetPathForMacroResultSuccess)
        assert resolved_name.resolved_path.name == "my_show.txt"

    def test_adopting_registers_the_orchestrators_workflow_unlisted_under_its_id(self, tmp_path: Path) -> None:
        """The worker's entry carries the orchestrator's id and stays out of the worker's workflow list."""
        context_manager = self._worker_context_manager(tmp_path)
        workflow_file = self._workflow_file(tmp_path / "w.py")

        with self._running_in(context_manager, "peer-id", "w", str(workflow_file), None):
            assert context_manager.get_current_workflow_id() == "peer-id"

        registry = context_manager.engine.workflow_registry
        assert registry.get("peer-id").listed is False
        assert registry.list_workflows() == {}

    def test_adopting_an_unsaved_workflow_answers_its_working_directory(self, tmp_path: Path) -> None:
        context_manager = self._worker_context_manager(tmp_path)

        with self._running_in(
            context_manager, _PEER_WORKFLOW_ID, f"unsaved:{_PEER_WORKFLOW_ID}", None, str(tmp_path / "shots")
        ):
            assert context_manager.get_current_workflow_name() == f"unsaved:{_PEER_WORKFLOW_ID}"
            assert _file_path(context_manager) is None
            assert context_manager.get_current_workflow().working_directory == str(tmp_path / "shots")

    def test_adopting_follows_the_orchestrator_saving_its_workflow(self, tmp_path: Path) -> None:
        """An orchestrator that first saved the workflow since the last node moves this engine's entry, same id."""
        context_manager = self._worker_context_manager(tmp_path)
        context_manager.adopt_orchestrator_workflow(_PEER_WORKFLOW_ID, f"unsaved:{_PEER_WORKFLOW_ID}", None, None)
        workflow_file = self._workflow_file(tmp_path / "saved.py")

        with self._running_in(context_manager, _PEER_WORKFLOW_ID, "saved", str(workflow_file), None):
            assert context_manager.get_current_workflow_id() == _PEER_WORKFLOW_ID
            assert context_manager.get_current_workflow_name() == "saved"
            assert _file_path(context_manager) == str(workflow_file)

    def test_adopting_takes_the_orchestrators_id_for_a_file_known_here_under_another(self, tmp_path: Path) -> None:
        """The orchestrator's id is the authority: this engine's stale entry for the file is replaced, not used."""
        context_manager = self._worker_context_manager(tmp_path)
        registry = context_manager.engine.workflow_registry
        workflow_file = self._workflow_file(tmp_path / "w.py")
        local = registry.register_file(
            workflow_file,
            WorkflowMetadata(
                name="w",
                schema_version=WorkflowMetadata.LATEST_SCHEMA_VERSION,
                engine_version_created_with="test",
                node_libraries_referenced=[],
            ),
        )

        with self._running_in(context_manager, "orchestrator-id", "w", str(workflow_file), None):
            assert context_manager.get_current_workflow_id() == "orchestrator-id"

        assert registry.find_by_id(local.workflow_id) is None
        assert registry.find_by_path(workflow_file) is registry.get("orchestrator-id")

    def test_adopting_moves_the_orchestrators_unsaved_entry_onto_a_file_known_here_under_another_id(
        self, tmp_path: Path
    ) -> None:
        """The orchestrator first saved its unsaved workflow onto a file this engine scanned under another id."""
        context_manager = self._worker_context_manager(tmp_path)
        registry = context_manager.engine.workflow_registry
        context_manager.adopt_orchestrator_workflow(_PEER_WORKFLOW_ID, f"unsaved:{_PEER_WORKFLOW_ID}", None, None)
        workflow_file = self._workflow_file(tmp_path / "b.py")
        local = registry.register_file(
            workflow_file,
            WorkflowMetadata(
                name="b",
                schema_version=WorkflowMetadata.LATEST_SCHEMA_VERSION,
                engine_version_created_with="test",
                node_libraries_referenced=[],
            ),
        )

        with self._running_in(context_manager, _PEER_WORKFLOW_ID, "b", str(workflow_file), None):
            assert context_manager.get_current_workflow_id() == _PEER_WORKFLOW_ID
            assert _file_path(context_manager) == str(workflow_file)

        assert registry.find_by_id(local.workflow_id) is None

    def test_adopting_a_file_that_is_gone_resolves_paths_in_its_folder(self, tmp_path: Path) -> None:
        """The orchestrator still has the workflow open at that path, so it resolves paths in that folder."""
        context_manager = self._worker_context_manager(tmp_path)
        missing = tmp_path / "shots" / "moved_away.py"

        with self._running_in(context_manager, _PEER_WORKFLOW_ID, "moved_away", str(missing), None):
            assert context_manager.get_current_workflow_id() == _PEER_WORKFLOW_ID
            assert _file_path(context_manager) is None
            assert context_manager.get_current_workflow().working_directory == str(tmp_path / "shots")

    def test_a_sweep_closes_the_runtimes_and_drops_the_entries_made_for_them(self, tmp_path: Path) -> None:
        """A long-lived worker does not keep an entry for every orchestrator workflow it ever ran a node for."""
        context_manager = self._worker_context_manager(tmp_path)
        engine = context_manager.engine
        context_manager.adopt_orchestrator_workflow(_PEER_WORKFLOW_ID, f"unsaved:{_PEER_WORKFLOW_ID}", None, None)
        context_manager.adopt_orchestrator_workflow(
            _OTHER_PEER_WORKFLOW_ID, f"unsaved:{_OTHER_PEER_WORKFLOW_ID}", None, None
        )

        assert engine.sweep_worker_workflows() == 2  # noqa: PLR2004

        assert not engine.worker_workflows.holds(_PEER_WORKFLOW_ID)
        assert not engine.worker_workflows.holds(_OTHER_PEER_WORKFLOW_ID)
        assert engine.workflow_registry.find_by_id(_PEER_WORKFLOW_ID) is None
        assert engine.workflow_registry.find_by_id(_OTHER_PEER_WORKFLOW_ID) is None

    def test_a_sweep_keeps_the_runtime_a_node_is_running_in(self, tmp_path: Path) -> None:
        context_manager = self._worker_context_manager(tmp_path)
        engine = context_manager.engine
        busy = context_manager.adopt_orchestrator_workflow(
            _PEER_WORKFLOW_ID, f"unsaved:{_PEER_WORKFLOW_ID}", None, None
        )

        with engine.run_in_worker_workflow(busy):
            assert engine.sweep_worker_workflows() == 0

        assert engine.worker_workflows.find(_PEER_WORKFLOW_ID) is busy
        assert engine.workflow_registry.find_by_id(_PEER_WORKFLOW_ID) is not None

    def test_a_sweep_keeps_an_entry_from_this_engines_scan(self, tmp_path: Path) -> None:
        """The scanned entry goes to the orchestrator's id, and stays listed, so the sweep keeps it."""
        context_manager = self._worker_context_manager(tmp_path)
        registry = context_manager.engine.workflow_registry
        workflow_file = self._workflow_file(tmp_path / "scanned.py")
        registry.register_file(
            workflow_file,
            WorkflowMetadata(
                name="scanned",
                schema_version=WorkflowMetadata.LATEST_SCHEMA_VERSION,
                engine_version_created_with="test",
                node_libraries_referenced=[],
            ),
        )
        context_manager.adopt_orchestrator_workflow("peer-id", "scanned", str(workflow_file), None)

        context_manager.engine.sweep_worker_workflows()

        kept = registry.find_by_id("peer-id")
        assert kept is not None
        assert kept.listed
        assert registry.find_by_path(workflow_file) is kept

    def test_the_adopted_workflow_has_an_indexable_stack(self, tmp_path: Path) -> None:
        """The runtime gives the worker a context stack of its own, so readers that index it stay safe."""
        context_manager = self._worker_context_manager(tmp_path)
        workflow_file = self._workflow_file(tmp_path / "w.py")

        with self._running_in(context_manager, "w-id", "w", str(workflow_file), None):
            assert context_manager.has_current_workflow() is True
            assert context_manager.has_current_flow() is False
            assert context_manager.get_current_workflow_name() == "w"
            assert _file_path(context_manager) == str(workflow_file)

    def test_each_orchestrator_workflow_keeps_one_runtime(self, tmp_path: Path) -> None:
        """Adopting the same workflow again returns its runtime; another workflow gets its own."""
        context_manager = self._worker_context_manager(tmp_path)
        first = self._workflow_file(tmp_path / "first.py")
        second = self._workflow_file(tmp_path / "second.py")
        first_runtime = context_manager.adopt_orchestrator_workflow("first-id", "first", str(first), None)
        second_runtime = context_manager.adopt_orchestrator_workflow("second-id", "second", str(second), None)

        again = context_manager.adopt_orchestrator_workflow("second-id", "second", str(second), None)

        assert again is second_runtime
        assert first_runtime is not second_runtime
        with self._running_in(context_manager, "second-id", "second", str(second), None):
            assert context_manager.get_current_workflow_id() == "second-id"
            assert context_manager.get_current_workflow_name() == "second"

    def test_a_node_from_an_orchestrator_with_no_workflow_is_refused(self, tmp_path: Path) -> None:
        """An orchestrator with no workflow gives the worker no workflow to build the node's copy in.

        An earlier node's workflow must not be used either: the worker would resolve `{workflow_dir}` to
        that folder while the orchestrator degraded to workspace-relative, and write a real file
        where the orchestrator does not read.
        """
        context_manager = self._worker_context_manager(tmp_path)
        workflow_file = self._workflow_file(tmp_path / "showA.py")
        with self._running_in(context_manager, "show-a", "showA", str(workflow_file), None):
            pass

        with pytest.raises(context_manager.OrchestratorWorkflowError, match="no workflow was open"):
            context_manager.adopt_orchestrator_workflow(None, None, None, None)

    def test_dispatch_snapshot_carries_the_whole_context_of_the_workflow_it_is_handed(
        self,
        project_manager_with_template: ProjectManager,
    ) -> None:
        """Raw context, not a resolved path: derived values are then computed by the peer."""
        entry = MagicMock(
            workflow_id="show_id", working_directory="/shows/my_show", absolute_path=Path("/shows/my_show/my_show.py")
        )
        entry.name = "my_show"
        project_manager_with_template._engine = MagicMock()
        project_manager_with_template._engine.workflow_registry.get.return_value = entry
        workflow = WorkflowRuntime("show_id", MagicMock())

        snapshot = project_manager_with_template.workflow_context_for_dispatch(workflow)

        project_manager_with_template._engine.workflow_registry.get.assert_called_once_with("show_id")
        assert snapshot.workflow_id == "show_id"
        assert snapshot.name == "my_show"
        assert snapshot.file_path == str(Path("/shows/my_show/my_show.py"))
        assert snapshot.working_directory == "/shows/my_show"

    def test_builtin_workflow_dir_resolves_correctly(
        self,
        project_manager_with_template: ProjectManager,
    ) -> None:
        """Test that {workflow_dir} resolves to the workflow file's parent directory."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        # The workflow's file, as its registry entry reports it.
        workflow = _hand_workflow(project_manager_with_template, file_path="/workspace/my_project/my_workflow.json")

        parsed_macro = ParsedMacro("{workflow_dir}/output.txt")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request, workflow)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/my_project/output.txt")

    def test_builtin_workflow_dir_no_current_workflow(self, project_manager_with_template: ProjectManager) -> None:
        """Test that required {workflow_dir} fails when there is no current workflow."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        _engine_with_nothing_open(project_manager_with_template)

        parsed_macro = ParsedMacro("{workflow_dir}/output.txt")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "the request has no workflow" in str(result.result_details)

    def test_builtin_workflow_dir_optional_skipped_when_no_workflow(
        self, project_manager_with_template: ProjectManager
    ) -> None:
        """Test that optional {workflow_dir?:/} is skipped (not an error) when no current workflow."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        _engine_with_nothing_open(project_manager_with_template)

        parsed_macro = ParsedMacro("{workflow_dir?:/}staticfiles/output.txt")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("staticfiles/output.txt")

    @pytest.mark.parametrize(
        "macro", ["{workflow_dir}/staticfiles/output.txt", "{workflow_dir?:/}staticfiles/output.txt"]
    )
    @pytest.mark.parametrize("working_directory", [None, "/shows/my_show"])
    def test_builtin_workflow_dir_unregistered_workflow_answers_save_folder(
        self,
        project_manager_with_template: ProjectManager,
        caplog: pytest.LogCaptureFixture,
        macro: str,
        working_directory: str | None,
    ) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        expected_folder = resolve_path_safely(Path("/workspace"))
        if working_directory is not None:
            expected_folder = resolve_path_safely(Path(working_directory))
            working_directory = str(expected_folder)

        workflow = _hand_workflow(project_manager_with_template, name="workflow_5", working_directory=working_directory)

        parsed_macro = ParsedMacro(macro)
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = project_manager_with_template.on_get_path_for_macro_request(request, workflow)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == expected_folder / "staticfiles/output.txt"
        assert not [r for r in caplog.records if r.name == "griptape_nodes" and r.levelno >= logging.WARNING]

    def test_builtin_optional_degradation_is_logged(
        self,
        project_manager_with_template: ProjectManager,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Dropping an unresolvable optional builtin is observable, not silent.

        `{workflow_dir?:/}outputs/image.png` degrades to a PLAUSIBLE workspace-relative path
        rather than an error, so without a log line the only symptom is media that resolves to a
        file which was never written there. `ProjectVariableResolver._resolve_macro_string` warns
        on its own copy of this degradation; this is the path GetPathForMacro takes, and it is the
        one the `workflow_dir` regression tests above drive.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        _engine_with_nothing_open(project_manager_with_template)

        parsed_macro = ParsedMacro("{workflow_dir?:/}outputs/image.png")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/image.png")
        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("workflow_dir" in msg and "dropping it from the path" in msg for msg in warning_messages), (
            f"Expected a warning about the dropped optional builtin, got: {warning_messages}"
        )

    def test_builtin_workflow_dir_survives_stale_registry_key(
        self,
        project_manager_with_template: ProjectManager,
    ) -> None:
        """{workflow_dir} answers from the retained path when the registry key has gone stale.

        Regression guard for a silent broken-media bug. Registry keys are derived against the
        active workspace, so switching projects re-registers every workflow under a new key and
        a lookup by the old name misses even though the file is on disk and saved. Before the
        retained path existed, that miss raised, `{workflow_dir?:/}` swallowed it as optional,
        and `{outputs}` collapsed from the workflow's own folder to a workspace-relative path --
        so saved images resolved to a location they were never written to, with no error.
        """
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/workspace")

        # Stale: keyed against the workspace that was active when the workflow was opened.
        workflow = _hand_workflow(
            project_manager_with_template, name="stale/key/my_workflow", file_path="/elsewhere/shot_042/my_workflow.py"
        )

        parsed_macro = ParsedMacro("{workflow_dir?:/}outputs/image.png")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request, workflow)

        assert isinstance(result, GetPathForMacroResultSuccess)
        # Anchored to the workflow, NOT degraded to a bare workspace-relative "outputs".
        assert result.resolved_path == Path("/elsewhere/shot_042/outputs/image.png")
        cast(
            "MagicMock", project_manager_with_template._engine
        ).workflow_registry.get_workflow_by_name.assert_not_called()

    def test_builtin_static_files_dir_resolves_from_config(self, project_manager_with_template: ProjectManager) -> None:
        """Test that {static_files_dir} resolves to the configured static_files_directory setting."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        cast("Mock", project_manager_with_template._config_manager).get_config_value.return_value = "my_static"
        cast("Mock", project_manager_with_template._config_manager).workspace_path = Path("/test")

        parsed_macro = ParsedMacro("{static_files_dir}/output.png")
        request = GetPathForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("my_static/output.png")

    def test_builtin_override_matching_value_allowed(self, project_manager_with_template: ProjectManager) -> None:
        """Test that providing matching value for builtin variable is allowed."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{project_dir}/output.txt")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={"project_dir": "/test"},
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/test/output.txt")

    def test_builtin_override_different_value_rejected(self, project_manager_with_template: ProjectManager) -> None:
        """Test that providing different value for builtin variable is rejected."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{project_dir}/output.txt")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={"project_dir": "/different"},
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.RESERVED_NAME_COLLISION
        assert result.conflicting_variables == {"project_dir"}
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "cannot override builtin variables" in str(result.result_details)


class TestUnresolvedSequenceSlotBehavior:
    """Test the ``unresolved_sequence_slot_behavior`` flag on ``GetPathForMacroRequest``.

    Each behavior is tested against a required ``{###}`` slot with no bound
    value. The default (``FAIL``) is the write-path contract; the other three
    behaviors are opt-ins for previewers.
    """

    def test_fail_returns_missing_required_for_required_sequence_slot(
        self, project_manager_with_template: ProjectManager
    ) -> None:
        """Default FAIL behavior surfaces MISSING_REQUIRED_VARIABLES so the write-path seed step can fire."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###}.png")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.FAIL,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES
        assert result.missing_variables == {"_index"}

    def test_render_sequence_pattern_renders_bare_hashes(self, project_manager_with_template: ProjectManager) -> None:
        """RENDER_SEQUENCE_PATTERN emits ``###`` (no braces) into the resolved path."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###}.png")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.RENDER_SEQUENCE_PATTERN,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert str(result.resolved_path) == "render_v###.png"

    def test_render_sequence_pattern_matches_source_width(self, project_manager_with_template: ProjectManager) -> None:
        """A ``{#####}`` slot renders as ``#####`` — width flows through, still bare hashes."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("frame_{#####}.exr")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.RENDER_SEQUENCE_PATTERN,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert str(result.resolved_path) == "frame_#####.exr"

    def test_start_at_zero_seeds_index_zero(self, project_manager_with_template: ProjectManager) -> None:
        """START_AT_ZERO seeds ``_index = 0`` — a ``{###}`` slot renders as ``000``."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###}.png")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.START_AT_ZERO,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert str(result.resolved_path) == "render_v000.png"

    def test_start_at_one_seeds_index_one(self, project_manager_with_template: ProjectManager) -> None:
        """START_AT_ONE matches the write-path seed — a ``{###}`` slot renders as ``001``."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###}.png")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.START_AT_ONE,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert str(result.resolved_path) == "render_v001.png"

    def test_optional_sequence_slot_is_omitted_regardless_of_behavior(
        self, project_manager_with_template: ProjectManager
    ) -> None:
        """Optional ``{###?}`` slots are always omitted when unbound — the flag doesn't matter.

        FAIL is the interesting case: optional slots must NOT trigger MISSING_REQUIRED_VARIABLES.
        The three non-FAIL behaviors must not substitute into an optional slot either — the
        contract is "only required slots are affected."
        """
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###?}.png")

        for behavior in UnresolvedSequenceSlotBehavior:
            request = GetPathForMacroRequest(
                parsed_macro=parsed_macro,
                variables={},
                unresolved_sequence_slot_behavior=behavior,
            )
            result = project_manager_with_template.on_get_path_for_macro_request(request)

            assert isinstance(result, GetPathForMacroResultSuccess), (
                f"Behavior {behavior} unexpectedly failed on optional slot"
            )
            # Optional slot is omitted → the ``_v`` separator survives but no digits/hashes are emitted.
            assert str(result.resolved_path) == "render_v.png", (
                f"Behavior {behavior} altered an optional slot; got {result.resolved_path!r}"
            )

    def test_bound_sequence_variable_ignores_behavior_flag(self, project_manager_with_template: ProjectManager) -> None:
        """When the caller binds ``_index`` explicitly, the flag is a no-op."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("render_v{###}.png")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={"_index": 42},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.RENDER_SEQUENCE_PATTERN,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        assert str(result.resolved_path) == "render_v042.png"

    def test_no_sequence_slot_ignores_behavior_flag(self, project_manager_with_template: ProjectManager) -> None:
        """Macros with no sequence slot are unaffected by the flag."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import UnresolvedSequenceSlotBehavior

        parsed_macro = ParsedMacro("plain/{file_name}.txt")

        request = GetPathForMacroRequest(
            parsed_macro=parsed_macro,
            variables={"file_name": "hello"},
            unresolved_sequence_slot_behavior=UnresolvedSequenceSlotBehavior.RENDER_SEQUENCE_PATTERN,
        )

        result = project_manager_with_template.on_get_path_for_macro_request(request)

        assert isinstance(result, GetPathForMacroResultSuccess)
        # `resolved_path` is a `pathlib.Path`; compare with a `Path` so the
        # assertion is platform-agnostic (Windows uses `\`, POSIX uses `/`).
        assert result.resolved_path == Path("plain/hello.txt")


class TestProjectManagerGetStateForMacro:
    """Test ProjectManager GetStateForMacro request handler."""

    @pytest.fixture
    def project_manager_with_current_project(self) -> ProjectManager:
        """Create a ProjectManager with current project set."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        project_path = Path("/test/project.yml")
        project_id = str(project_path)

        # Parse macros first
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        # Create ProjectInfo with fully populated caches
        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_path,
            project_base_dir=project_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        # Set up new consolidated dict
        pm._successfully_loaded_project_templates[project_id] = project_info
        pm._current_project_id = project_id

        return pm

    def test_get_state_for_macro_no_current_project(self) -> None:
        """Test GetStateForMacro fails when current project ID does not resolve to a loaded template."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)
        # Drop the system defaults loaded in __init__ so the current project ID
        # no longer resolves -- simulating the same failure as "no project set".
        pm._successfully_loaded_project_templates.clear()

        parsed_macro = ParsedMacro("{file_name}.txt")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = pm.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultFailure)
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "no current project is set" in str(result.result_details)

    def test_get_state_for_macro_all_variables_satisfied(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro when all variables are satisfied."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{file_name}.{ext}")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={"file_name": "output", "ext": "txt"})

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultSuccess)
        var_names = {v.name for v in result.all_variables}
        assert var_names == {"file_name", "ext"}
        assert result.satisfied_variables == {"file_name", "ext"}
        assert result.missing_required_variables == set()
        assert result.conflicting_variables == set()
        assert result.can_resolve is True

    def test_get_state_for_macro_missing_required_variables(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro when required variables are missing."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{file_name}.{ext}")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={"file_name": "output"})

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultSuccess)
        assert result.satisfied_variables == {"file_name"}
        assert result.missing_required_variables == {"ext"}
        assert result.can_resolve is False

    def test_get_state_for_macro_conflicting_variables_directory(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro when user provides directory name."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{inputs}/{file_name}.txt")

        request = GetStateForMacroRequest(
            parsed_macro=parsed_macro, variables={"inputs": "custom_inputs", "file_name": "output"}
        )

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultSuccess)
        assert "inputs" in result.conflicting_variables
        assert result.can_resolve is False

    def test_get_state_for_macro_builtin_variable_satisfied(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro with satisfied builtin variable."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{workspace_dir}/output.txt")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultSuccess)
        assert result.satisfied_variables == {"workspace_dir"}
        assert result.can_resolve is True

    def test_get_state_for_macro_builtin_variable_fails(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro fails when builtin variable cannot be resolved."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        mock_context_manager = Mock()
        mock_context_manager.has_current_workflow.return_value = False
        project_manager_with_current_project._engine = MagicMock()
        project_manager_with_current_project._engine.only_open_workflow_or_none.return_value = None
        project_manager_with_current_project._engine.context_manager = mock_context_manager

        parsed_macro = ParsedMacro("{workflow_name}_output.txt")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={})

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultFailure)
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "workflow_name" in str(result.result_details)
        assert "cannot be resolved" in str(result.result_details)

    def test_get_state_for_macro_conflicting_builtin_override(
        self, project_manager_with_current_project: ProjectManager
    ) -> None:
        """Test GetStateForMacro when user tries to override builtin with different value."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        parsed_macro = ParsedMacro("{project_dir}/output.txt")

        request = GetStateForMacroRequest(parsed_macro=parsed_macro, variables={"project_dir": "/different"})

        result = project_manager_with_current_project.on_get_state_for_macro_request(request)

        assert isinstance(result, GetStateForMacroResultSuccess)
        assert "project_dir" in result.conflicting_variables
        assert result.can_resolve is False


class TestProjectManagerGetCurrentProject:
    """Test ProjectManager GetCurrentProject request handler."""

    def test_get_current_project_no_project_set(self) -> None:
        """Test GetCurrentProject fails when current project ID does not resolve to a loaded template."""
        from griptape_nodes.retained_mode.events.project_events import (
            GetCurrentProjectRequest,
            GetCurrentProjectResultFailure,
        )

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)
        # Drop the system defaults loaded in __init__ so the current project ID
        # no longer resolves to a loaded template.
        pm._successfully_loaded_project_templates.clear()

        request = GetCurrentProjectRequest()
        result = pm.on_get_current_project_request(request)

        assert isinstance(result, GetCurrentProjectResultFailure)
        assert "project not found" in str(result.result_details)

    def test_get_current_project_returns_project_info(self) -> None:
        """Test GetCurrentProject returns complete ProjectInfo."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            GetCurrentProjectRequest,
            GetCurrentProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        project_path = Path("/test/project.yml")
        project_id = str(project_path)

        # Parse macros first
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        # Create ProjectInfo
        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_path,
            project_base_dir=project_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        pm._successfully_loaded_project_templates[project_id] = project_info
        pm._current_project_id = project_id

        request = GetCurrentProjectRequest()
        result = pm.on_get_current_project_request(request)

        assert isinstance(result, GetCurrentProjectResultSuccess)
        assert result.project_info == project_info
        assert result.project_info.project_id == project_id
        assert result.project_info.template == DEFAULT_PROJECT_TEMPLATE
        assert result.project_info.project_base_dir == Path("/test")
        assert result.project_info.validation.status == ProjectValidationStatus.GOOD

    def test_get_current_project_id_not_found_in_templates(self) -> None:
        """Test GetCurrentProject fails when current project ID is not in loaded templates."""
        from griptape_nodes.retained_mode.events.project_events import (
            GetCurrentProjectRequest,
            GetCurrentProjectResultFailure,
        )

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        # Set current project ID but don't add to loaded templates
        pm._current_project_id = "missing_project"

        request = GetCurrentProjectRequest()
        result = pm.on_get_current_project_request(request)

        assert isinstance(result, GetCurrentProjectResultFailure)
        assert "project not found" in str(result.result_details)


class TestProjectManagerListProjectTemplates:
    """Test ProjectManager ListProjectTemplates request handler."""

    @pytest.mark.asyncio
    async def test_list_project_templates_empty(self) -> None:
        """Test ListProjectTemplates with no projects loaded."""
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        request = ListProjectTemplatesRequest(include_system_builtins=False)
        result = await pm.on_list_project_templates_request(request)

        assert isinstance(result, ListProjectTemplatesResultSuccess)
        assert result.successfully_loaded == []
        assert result.failed_to_load == []

    @pytest.mark.asyncio
    async def test_list_project_templates_successfully_loaded(self) -> None:
        """Test ListProjectTemplates returns successfully loaded projects."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = Path("/workspace")
        mock_config.read_config_file_value.return_value = None
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        # Add two successfully loaded projects
        project1_path = Path("/test/project1.yml")
        project1_id = str(project1_path)
        validation1 = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation1)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation1)

        project_info1 = ProjectInfo(
            project_id=project1_id,
            project_file_path=project1_path,
            project_base_dir=project1_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation1,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        project2_path = Path("/test/project2.yml")
        project2_id = str(project2_path)
        validation2 = ProjectValidationInfo(status=ProjectValidationStatus.FLAWED)
        situation_schemas2 = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation2)
        directory_schemas2 = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation2)

        project_info2 = ProjectInfo(
            project_id=project2_id,
            project_file_path=project2_path,
            project_base_dir=project2_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation2,
            parsed_situation_schemas=situation_schemas2,
            parsed_directory_schemas=directory_schemas2,
        )

        pm._successfully_loaded_project_templates[project1_id] = project_info1
        pm._successfully_loaded_project_templates[project2_id] = project_info2

        request = ListProjectTemplatesRequest(include_system_builtins=False)
        result = await pm.on_list_project_templates_request(request)

        assert isinstance(result, ListProjectTemplatesResultSuccess)
        assert result.failed_to_load == []

        # Verify both projects are in successfully_loaded
        project_ids = {info.project_id for info in result.successfully_loaded}
        assert project_ids == {project1_id, project2_id}

    @pytest.mark.asyncio
    async def test_list_project_templates_with_failures(self) -> None:
        """Test ListProjectTemplates returns failed projects."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        # Add a failed project to registered_template_status
        failed_path = Path("/test/failed.yml")
        failed_validation = ProjectValidationInfo(status=ProjectValidationStatus.UNUSABLE)
        failed_validation.add_error("template", "Invalid YAML")

        pm._registered_template_status[failed_path] = failed_validation

        request = ListProjectTemplatesRequest(include_system_builtins=False)
        result = await pm.on_list_project_templates_request(request)

        assert isinstance(result, ListProjectTemplatesResultSuccess)
        assert result.successfully_loaded == []
        assert len(result.failed_to_load) == 1
        assert result.failed_to_load[0].project_id == str(failed_path)
        assert result.failed_to_load[0].validation.status == ProjectValidationStatus.UNUSABLE

    @pytest.mark.asyncio
    async def test_list_project_templates_filters_system_builtins(self) -> None:
        """Test ListProjectTemplates filters system builtins when requested."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        mock_config = Mock()
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        # Add system defaults
        validation_sys = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation_sys)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation_sys)

        system_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,
            project_base_dir=Path("/workspace"),
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation_sys,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        pm._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = system_info

        # Test with include_system_builtins=False (default)
        request_no_builtins = ListProjectTemplatesRequest(include_system_builtins=False)
        result_no_builtins = await pm.on_list_project_templates_request(request_no_builtins)

        assert isinstance(result_no_builtins, ListProjectTemplatesResultSuccess)
        assert result_no_builtins.successfully_loaded == []

        # Test with include_system_builtins=True
        request_with_builtins = ListProjectTemplatesRequest(include_system_builtins=True)
        result_with_builtins = await pm.on_list_project_templates_request(request_with_builtins)

        assert isinstance(result_with_builtins, ListProjectTemplatesResultSuccess)
        assert len(result_with_builtins.successfully_loaded) == 1
        assert result_with_builtins.successfully_loaded[0].project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_list_project_templates_mixed_state(self) -> None:
        """Test ListProjectTemplates with mix of successful and failed projects."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = Path("/workspace")
        mock_config.read_config_file_value.return_value = None
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        # Add successful project
        success_path = Path("/test/success.yml")
        success_id = str(success_path)
        validation_success = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation_success)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation_success)

        success_info = ProjectInfo(
            project_id=success_id,
            project_file_path=success_path,
            project_base_dir=success_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation_success,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        pm._successfully_loaded_project_templates[success_id] = success_info
        pm._registered_template_status[success_path] = validation_success

        # Add failed project
        failed_path = Path("/test/failed.yml")
        failed_validation = ProjectValidationInfo(status=ProjectValidationStatus.UNUSABLE)
        failed_validation.add_error("template", "Parse error")

        pm._registered_template_status[failed_path] = failed_validation

        request = ListProjectTemplatesRequest(include_system_builtins=False)
        result = await pm.on_list_project_templates_request(request)

        assert isinstance(result, ListProjectTemplatesResultSuccess)
        assert len(result.successfully_loaded) == 1
        assert len(result.failed_to_load) == 1
        assert result.successfully_loaded[0].project_id == success_id
        assert result.failed_to_load[0].project_id == str(failed_path)

    @pytest.mark.asyncio
    async def test_list_marks_incompatible_engine_version(self) -> None:
        """A project whose adjacent config pins an unsatisfiable engine_version is flagged incompatible."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = Path("/workspace")
        # The running engine cannot satisfy this pin, so the verdict must be incompatible.
        mock_config.read_config_file_value.return_value = ">=99"
        mock_secrets = Mock()
        mock_event_manager = Mock()
        _stub_config_for_listing(mock_config)
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        project_path = Path("/test/pinned.yml")
        project_id = str(project_path)
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        pm._successfully_loaded_project_templates[project_id] = ProjectInfo(
            project_id=project_id,
            project_file_path=project_path,
            project_base_dir=project_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )

        result = await pm.on_list_project_templates_request(ListProjectTemplatesRequest(include_system_builtins=False))

        assert isinstance(result, ListProjectTemplatesResultSuccess)
        info = result.successfully_loaded[0]
        assert info.engine_version_compatible is False
        assert info.required_engine_version == ">=99"
        assert info.engine_version_reason is not None


class TestProjectManagerAttemptMapAbsolutePathToProject:
    """Test ProjectManager AttemptMapAbsolutePathToProject event handler."""

    def test_attempt_map_path_inside_project_directory(self, project_manager: ProjectManager) -> None:
        """Test mapping an absolute path that's inside a project directory."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Set up project with outputs directory
        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in DEFAULT_PROJECT_TEMPLATE.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY

        # Mock secrets manager
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes.ContextManager()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False  # No workflow needed for this test
            mock_engine.context_manager = mock_context

            # Test path inside outputs directory
            absolute_path = project_base / "outputs" / "renders" / "file.png"

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
            assert result.mapped_path == "{outputs}/renders/file.png"

    def test_attempt_map_path_outside_project_directories(self, project_manager: ProjectManager) -> None:
        """Test mapping an absolute path that's outside all project directories."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Set up project
        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in DEFAULT_PROJECT_TEMPLATE.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY

        # Mock secrets manager
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes.ConfigManager() and ContextManager()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False  # No workflow needed for this test
            mock_engine.context_manager = mock_context

            # Test path outside project
            absolute_path = Path("/Users/test/Downloads/file.png")

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
            assert result.mapped_path is None

    def test_attempt_map_path_no_current_project(self, project_manager: ProjectManager) -> None:
        """Test mapping when current project ID does not resolve to a loaded template (returns failure)."""
        from griptape_nodes.retained_mode.events.project_events import AttemptMapAbsolutePathToProjectResultFailure

        # Clear the system defaults loaded in __init__ to simulate no resolvable project
        project_manager._successfully_loaded_project_templates.clear()

        absolute_path = Path("/Users/test/project/outputs/file.png")

        request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
        result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

        # Should return failure because no current project (cannot perform operation)
        assert isinstance(result, AttemptMapAbsolutePathToProjectResultFailure)
        assert "no current project" in str(result.result_details).lower()

    def test_attempt_map_path_longest_prefix_matching(self, project_manager: ProjectManager) -> None:
        """Test that longest prefix matching works correctly for nested directories."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Set up project
        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in DEFAULT_PROJECT_TEMPLATE.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY

        # Mock secrets manager
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes.ConfigManager() and ContextManager()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False  # No workflow needed for this test
            mock_engine.context_manager = mock_context

            # Test path inside outputs/inputs subdirectory (should match outputs, not inputs)
            absolute_path = project_base / "outputs" / "inputs" / "file.png"

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
            assert result.mapped_path == "{outputs}/inputs/file.png"

    def test_attempt_map_path_at_directory_root(self, project_manager: ProjectManager) -> None:
        """Test mapping a path that's exactly at a directory root (no subdirectories)."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Set up project
        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in DEFAULT_PROJECT_TEMPLATE.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY

        # Mock secrets manager
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes.ConfigManager() and ContextManager()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False  # No workflow needed for this test
            mock_engine.context_manager = mock_context

            # Test path exactly at outputs directory
            absolute_path = project_base / "outputs"

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
            assert result.mapped_path == "{outputs}"

    def test_attempt_map_path_fallback_to_project_dir(self, project_manager: ProjectManager) -> None:
        """Test that paths not in defined directories fall back to {project_dir}."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Set up project
        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in DEFAULT_PROJECT_TEMPLATE.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes.ConfigManager() and ContextManager()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False
            mock_engine.context_manager = mock_context

            # Test path inside project_base_dir but not in any defined directory
            absolute_path = project_base / "random_folder" / "file.txt"

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
            assert result.mapped_path == "{project_dir}/random_folder/file.txt"

    def test_attempt_map_path_with_unresolvable_builtin_variable(self, project_manager: ProjectManager) -> None:
        """Test that if a directory macro needs an unresolvable builtin, returns failure."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates import (
            DirectoryDefinition,
            ProjectTemplate,
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.events.project_events import AttemptMapAbsolutePathToProjectResultFailure
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        # Create a custom template with a directory that uses workflow_name (will fail without workflow)
        custom_template = ProjectTemplate(
            project_template_schema_version="0.1.0",
            name="test_project",
            directories={
                "outputs": DirectoryDefinition(name="outputs", path_macro="{workflow_name}_outputs"),
            },
            situations={},
        )

        project_base = Path("/Users/test/project")

        # Parse directory macros
        directory_schemas = {}
        for dir_name, dir_def in custom_template.directories.items():
            assert isinstance(dir_def.path_macro, str)
            directory_schemas[dir_name] = ParsedMacro(dir_def.path_macro)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=project_base / "project.yml",
            project_base_dir=project_base,
            template=custom_template,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas=directory_schemas,
        )

        project_manager._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        project_manager._current_project_id = SYSTEM_DEFAULTS_KEY
        project_manager._secrets_manager = Mock()
        project_manager._secrets_manager.resolve.return_value = "test_value"

        cast("Mock", project_manager._config_manager).workspace_path = project_base

        # Mock GriptapeNodes - workflow_name will fail because no workflow
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager, "_engine", mock_engine):
            cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.return_value = str(project_base)
            mock_config.workspace_path = project_base

            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False  # No workflow available
            mock_engine.context_manager = mock_context

            absolute_path = project_base / "outputs" / "file.png"

            request = AttemptMapAbsolutePathToProjectRequest(absolute_path=absolute_path)
            result = project_manager.on_attempt_map_absolute_path_to_project_request(request)

            # Should return failure because workflow_name cannot be resolved (operation cannot complete)
            assert isinstance(result, AttemptMapAbsolutePathToProjectResultFailure)
            result_message = str(result.result_details)
            assert "failed" in result_message.lower()
            assert "workflow" in result_message.lower() or "no current workflow" in result_message.lower()


class TestLoadWorkspaceProject:
    """Test _load_workspace_project and on_app_initialization_complete."""

    VALID_PROJECT_YAML = """\
project_template_schema_version: "0.1.0"
name: Workspace Project
situations:
  save_node_output:
    macro: "{outputs}/custom/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
"""

    def _setup_system_defaults(self, pm: ProjectManager, workspace_dir: str = "/workspace") -> None:
        """Load system defaults into pm, mirroring _load_system_defaults."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,
            project_base_dir=Path(workspace_dir),
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        pm._current_project_id = SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_load_workspace_project_not_present(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """No project file in workspace leaves system defaults as current project."""
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_load_workspace_project_loads_and_sets_current(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Valid griptape-nodes-project.yml is loaded and set as current project."""
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)
        assert str(workspace_project_path) in project_manager_with_empty_config._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_load_project_denied_by_policy_is_not_cached(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A LoadProject denial blocks the load: the project is not cached as usable."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
            CheckpointFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))
        project_path = tmp_path / WORKSPACE_PROJECT_FILE
        project_path.write_text(self.VALID_PROJECT_YAML)

        seen: dict[str, object] = {}

        def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            # Gate only the load; resolved facts (id + name) must be present even
            # though the project is not cached yet.
            if checkpoint.action == "LoadProject":
                seen["subject_id"] = checkpoint.subject_id
                seen["name"] = checkpoint.attributes.get("name")
                return CheckpointDenial(failures=(CheckpointFailure(detail="Ask your admin to grant this project."),))
            return None

        cast(
            "Mock", project_manager_with_empty_config._event_manager
        ).evaluate_authorization_checkpoint.side_effect = deny
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance
            result = await project_manager_with_empty_config._load_and_cache_project_template(
                project_path, persist_path=False
            )

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert "Ask your admin to grant this project." in str(result.result_details)
        # The denied project is never cached as usable.
        assert str(project_path) not in project_manager_with_empty_config._successfully_loaded_project_templates
        # The gate resolved the project's name from the in-hand template, not the cache.
        assert seen["name"] == "Workspace Project"

    @pytest.mark.asyncio
    async def test_load_workspace_project_merges_with_defaults(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Workspace project merges on top of defaults, preserving unoverridden situations."""
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config._load_workspace_project()

        project_info = project_manager_with_empty_config._successfully_loaded_project_templates[
            str(workspace_project_path)
        ]
        template = project_info.template

        # Overridden situation uses workspace macro
        assert "custom" in template.situations["save_node_output"].macro

        # Default-only situations are still present (inherited from defaults)
        assert "save_file" in template.situations
        assert "save_griptape_nodes_preview" in template.situations
        assert "copy_external_file" in template.situations

    @pytest.mark.asyncio
    async def test_load_workspace_project_read_failure_keeps_defaults(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A file read failure leaves system defaults as current project.

        _load_workspace_project now delegates to _load_and_cache_project_template, which
        reads via ReadFileRequest. Make the seed path a directory: it passes the
        _resolve_project_file_path existence check but fails the file read, so the
        delegated load returns a failure and the seed activation is skipped.
        """
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # A directory at the seed path exists but cannot be read as a file.
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.mkdir()

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_load_workspace_project_invalid_yaml_keeps_defaults(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Invalid YAML in project file leaves system defaults as current project."""
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # Invalid YAML on disk: the delegated loader reads it via ReadFileRequest, fails
        # to parse it into an overlay, and returns a failure without activating.
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text("not: valid: yaml: ][")

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_load_workspace_project_missing_workspace_dir_skips(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Workspace directory without a project file skips loading without error."""
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        self._setup_system_defaults(project_manager_with_empty_config)

        cast("Mock", project_manager_with_empty_config._config_manager).get_config_value.return_value = None
        # Point workspace_path at an empty directory so the existence check fails.
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            await project_manager_with_empty_config._load_workspace_project()

            mock_file_cls.assert_not_called()

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_app_initialization_complete_loads_workspace_project(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """on_app_initialization_complete sets workspace project as current when present."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | list | None:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)

    @pytest.mark.asyncio
    async def test_app_initialization_complete_uses_defaults_when_no_workspace_project(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """on_app_initialization_complete keeps system defaults when no workspace project file exists."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | list | None:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_app_initialization_complete_activates_seed_without_touching_defaults(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A seeded boot project is activated directly; the system-defaults gate is never consulted.

        Regression guard for the boot ordering: with a project_file/workspace seed present,
        on_app_initialization_complete activates the seed instead of first activating
        SYSTEM_DEFAULTS_KEY. So a license policy that denies the defaults rest state does not
        block boot -- the ACTIVATE_PROJECT checkpoint is never evaluated for SYSTEM_DEFAULTS_KEY.
        """
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | list | None:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        activated_subject_ids: list[str] = []

        def deny_defaults(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.action == CheckpointAction.ACTIVATE_PROJECT:
                activated_subject_ids.append(checkpoint.subject_id)
                if checkpoint.subject_id == SYSTEM_DEFAULTS_KEY:
                    return CheckpointDenial(
                        failures=(CheckpointFailure(detail="No license covers the default project."),)
                    )
            return None

        cast(
            "Mock", project_manager_with_empty_config._event_manager
        ).evaluate_authorization_checkpoint.side_effect = deny_defaults
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)
        assert project_manager_with_empty_config._initialization_complete is True
        # The defaults rest state was never activated, so its (denying) gate was never hit.
        assert SYSTEM_DEFAULTS_KEY not in activated_subject_ids

    @pytest.mark.asyncio
    async def test_app_initialization_complete_falls_back_to_defaults_when_seed_fails(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A seed that resolves but fails to load falls back to activating system defaults."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        # File exists so the seed path resolves, but its YAML cannot be parsed.
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text("not: valid: yaml: : :\n  - broken")

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | list | None:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with (
            patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls,
            caplog.at_level(logging.ERROR, logger="griptape_nodes"),
        ):
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value="not: valid: yaml: : :\n  - broken")
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY
        assert project_manager_with_empty_config._initialization_complete is True
        # The seed was resolved and attempted before the fallback: prove the ordering,
        # not just the endpoint (which a never-attempted seed would also satisfy).
        error_messages = [r.message for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            str(workspace_project_path) in msg and "Falling back to system defaults" in msg for msg in error_messages
        )

    @pytest.mark.asyncio
    async def test_app_initialization_complete_does_not_complete_when_no_seed_and_defaults_denied(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """With no seed and a policy that denies system defaults, boot cannot complete.

        This is the genuinely locked-out case: nothing is reachable, so the engine
        surfaces the failure rather than pretending to have activated a project.
        """
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        # No project_file seed and no workspace griptape-nodes-project.yml on disk.
        def get_config_value_side_effect(key: str, **_: object) -> str | dict | list | None:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        def deny_defaults(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.action == CheckpointAction.ACTIVATE_PROJECT and checkpoint.subject_id == SYSTEM_DEFAULTS_KEY:
                return CheckpointDenial(failures=(CheckpointFailure(detail="No license covers the default project."),))
            return None

        cast(
            "Mock", project_manager_with_empty_config._event_manager
        ).evaluate_authorization_checkpoint.side_effect = deny_defaults
        await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        # The denied activation left the current project untouched and boot short-circuited.
        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY
        assert project_manager_with_empty_config._initialization_complete is False

    @pytest.mark.asyncio
    async def test_load_workspace_project_uses_project_file_setting(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """When project_file config is set, that path is used instead of workspace default."""
        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # Project file is outside the workspace directory
        external_project_path = tmp_path / "external" / "my-project.yml"
        external_project_path.parent.mkdir(parents=True)
        external_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return str(external_project_path)
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == str(external_project_path)
        assert str(external_project_path) in project_manager_with_empty_config._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_load_workspace_project_uses_workspace_default_when_no_project_file_setting(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """When project_file config is None, falls back to workspace/griptape-nodes-project.yml."""
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)

    @pytest.mark.asyncio
    async def test_load_workspace_project_project_file_setting_nonexistent_falls_back_to_workspace(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """When project_file config points to a nonexistent file, falls back to the workspace default."""
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        nonexistent_path = tmp_path / "does_not_exist.yml"

        # Workspace default exists and should be loaded as fallback
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return str(nonexistent_path)
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)

    @pytest.mark.asyncio
    async def test_seed_child_inherits_parent_situations_and_directories(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A child activated as the boot seed inherits its parent's situations/directories.

        Regression for the bug where the seed loader merged only onto system defaults and
        dropped the parent chain (so a child seed lost its parent's situations/directories
        until a manual Reload from Disk). The seed now loads through the shared
        parent-chain-aware loader, so inheritance resolves on boot.
        """
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # Parent (registered elsewhere) defines a situation + directory the child does not.
        parent_dir = tmp_path / "parent"
        parent_dir.mkdir()
        parent_path = parent_dir / "griptape-nodes-project.yml"
        parent_path.write_text(
            "project_template_schema_version: '1.0.0'\n"
            "name: Parent\n"
            "id: parent-abc\n"
            "situations:\n"
            "  save_prompt:\n"
            "    macro: '{prompts}/{file_name_base}.{file_extension}'\n"
            "    policy:\n"
            "      on_collision: create_new\n"
            "      create_dirs: true\n"
            "directories:\n"
            "  prompts:\n"
            "    path_macro: prompts\n"
        )
        await project_manager_with_empty_config._load_and_cache_project_template(parent_path, persist_path=False)

        # Child is the workspace seed and declares only its parent link + an env var.
        child_path = tmp_path / WORKSPACE_PROJECT_FILE
        child_path.write_text(
            "project_template_schema_version: '1.0.0'\n"
            "name: Child\n"
            "id: child-xyz\n"
            "parent_project_id: 'parent-abc'\n"
            "environment:\n"
            "  SHOW: child\n"
        )

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return []
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path
        # Activation resolves the workspace via adjacent project config; return no
        # workspace_directory so the decision falls through to the global default.
        cast("Mock", project_manager_with_empty_config._config_manager).read_config_file.return_value = {}

        await project_manager_with_empty_config._load_workspace_project()

        assert project_manager_with_empty_config._current_project_id == "child-xyz"
        child_info = project_manager_with_empty_config._successfully_loaded_project_templates["child-xyz"]
        # Inherited from the parent (would be absent under the old defaults-only merge).
        assert "save_prompt" in child_info.template.situations
        assert "prompts" in child_info.template.directories
        # The child's own override is still applied.
        assert child_info.template.environment.get("SHOW") == "child"

    @pytest.mark.asyncio
    async def test_seed_child_resolves_id_parent_registered_only_in_config(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Boot resolves a child seed's id-parent that lives only in projects_to_register.

        Covers the ordering fix: on_app_initialization_complete builds the boot id-index
        before activating the seed, so an id-based parent that has not been loaded yet
        (only registered in projects_to_register) is still locatable when the seed's
        parent chain resolves.
        """
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        parent_dir = tmp_path / "parent"
        parent_dir.mkdir()
        parent_path = parent_dir / "griptape-nodes-project.yml"
        parent_path.write_text(
            "project_template_schema_version: '1.0.0'\n"
            "name: Parent\n"
            "id: parent-abc\n"
            "directories:\n"
            "  prompts:\n"
            "    path_macro: prompts\n"
        )

        # Child is the workspace-dir seed; only the parent is in projects_to_register.
        child_path = tmp_path / WORKSPACE_PROJECT_FILE
        child_path.write_text(
            "project_template_schema_version: '1.0.0'\nname: Child\nid: child-xyz\nparent_project_id: 'parent-abc'\n"
        )

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(parent_path)]
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path
        cast("Mock", project_manager_with_empty_config._config_manager).read_config_file.return_value = {}

        await project_manager_with_empty_config.on_app_initialization_complete(AppInitializationComplete())

        assert project_manager_with_empty_config._current_project_id == "child-xyz"
        child_info = project_manager_with_empty_config._successfully_loaded_project_templates["child-xyz"]
        assert "prompts" in child_info.template.directories
        # The boot id-index is boot-only and cleared once loading finishes.
        assert project_manager_with_empty_config._boot_id_to_file_path == {}


class TestLoadSelectsDefaultByMajor:
    """End-to-end: loading a project file merges it onto the default for its OWN major.

    Guards the integration the unit tests for default_template_for_version cannot: that
    the real load path (_load_and_cache_project_template -> _resolve_parent_chain -> merge)
    actually picks the v0 baseline for a v0 project and the v1 baseline for a v1 project.
    A v0 project keeps the legacy workspace-root-relative dirs; a v1 project gets the
    workflow-relative dirs. Both are parentless, so the base is the major-selected default.
    """

    V0_PROJECT_YAML = """\
project_template_schema_version: "0.5.1"
name: Legacy Project
"""

    V1_PROJECT_YAML = """\
project_template_schema_version: "1.0.0"
name: Modern Project
"""

    async def _load_yaml(self, pm: ProjectManager, tmp_path: Path, yaml_text: str):  # noqa: ANN202
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        project_path = tmp_path / "griptape-nodes-project.yml"
        project_path.write_text(yaml_text)
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=yaml_text)
            mock_file_cls.return_value = mock_file_instance
            result = await pm._load_and_cache_project_template(project_path, persist_path=False)
        assert isinstance(result, LoadProjectTemplateResultSuccess)
        return pm._successfully_loaded_project_templates[str(project_path)].template

    @pytest.mark.asyncio
    async def test_v0_project_loads_onto_v0_layout(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        template = await self._load_yaml(project_manager_with_empty_config, tmp_path, self.V0_PROJECT_YAML)
        # Legacy baseline: dirs are workspace-root relative (not workflow-relative).
        assert template.directories["inputs"].path_macro == "inputs"
        assert "{file_extension_directory" not in template.situations["save_node_output"].macro

    @pytest.mark.asyncio
    async def test_v1_project_loads_onto_v1_layout(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        template = await self._load_yaml(project_manager_with_empty_config, tmp_path, self.V1_PROJECT_YAML)
        # v1 baseline: workflow-relative dirs and file_extension_directory routing.
        assert template.directories["inputs"].path_macro == "{workflow_dir?:/}inputs"
        assert "{file_extension_directory" in template.situations["save_node_output"].macro

    @pytest.mark.asyncio
    async def test_malformed_version_loads_against_latest_without_crashing(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        # Version strings are user-controlled. The per-major merge-base selection must not raise
        # on a non-semver value (it would crash the load / boot); it falls back to the latest
        # default instead.
        template = await self._load_yaml(
            project_manager_with_empty_config,
            tmp_path,
            'project_template_schema_version: "not-a-version"\nname: Garbage\n',
        )
        # Fell back to the latest (v1) baseline rather than raising.
        assert template.directories["inputs"].path_macro == "{workflow_dir?:/}inputs"


class TestUpgradeProjectSchema:
    """Elective v0 -> v1 schema upgrade: restamp to latest major and re-save."""

    V0_PROJECT_YAML = """\
project_template_schema_version: "0.5.1"
name: Legacy Project
"""

    async def _load(self, pm: ProjectManager, tmp_path: Path, yaml_text: str) -> str:
        """Load a project from disk and return its registry id."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        project_path = tmp_path / "griptape-nodes-project.yml"
        project_path.write_text(yaml_text)
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=yaml_text)
            mock_file_cls.return_value = mock_file_instance
            result = await pm._load_and_cache_project_template(project_path, persist_path=False)
        assert isinstance(result, LoadProjectTemplateResultSuccess)
        return next(
            pid
            for pid, info in pm._successfully_loaded_project_templates.items()
            if info.project_file_path == canonicalize_for_identity(project_path)
        )

    @pytest.mark.asyncio
    async def test_upgrade_v0_to_latest_writes_new_major(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        from griptape_nodes.common.project_templates import ProjectTemplate
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultSuccess,
        )

        # A minimal v0 project: only name + version, no explicit directory/situation overrides.
        # On upgrade it must ADOPT the v1 layout, not pin the materialized v0 defaults.
        project_id = await self._load(project_manager_with_empty_config, tmp_path, self.V0_PROJECT_YAML)

        written: dict[str, str] = {}
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.write_text = lambda content: written.update(yaml=content)
            mock_file_cls.return_value = mock_file_instance
            result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
                UpgradeProjectSchemaRequest(project_id=project_id)
            )

        assert isinstance(result, UpgradeProjectSchemaResultSuccess)
        assert result.previous_schema_version == "0.5.1"
        assert result.new_schema_version == ProjectTemplate.LATEST_SCHEMA_VERSION
        # The re-saved file carries the new major version.
        assert f'"project_template_schema_version": "{ProjectTemplate.LATEST_SCHEMA_VERSION}"' in written["yaml"]
        # ADOPTION, not relabel: the project had no explicit directory override, so the upgraded
        # overlay must NOT pin the old v0 "inputs" macro -- it falls through to the v1 default.
        assert '"inputs"' not in written["yaml"]
        assert "directories" not in written["yaml"]

    @pytest.mark.asyncio
    async def test_upgrade_already_latest_is_failure(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        from griptape_nodes.common.project_templates import ProjectTemplate
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultFailure,
        )

        latest_yaml = f'project_template_schema_version: "{ProjectTemplate.LATEST_SCHEMA_VERSION}"\nname: Modern\n'
        project_id = await self._load(project_manager_with_empty_config, tmp_path, latest_yaml)

        result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
            UpgradeProjectSchemaRequest(project_id=project_id)
        )

        assert isinstance(result, UpgradeProjectSchemaResultFailure)
        assert "is not an older major than the latest" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_upgrade_unloaded_project_is_failure(self, project_manager_with_empty_config: ProjectManager) -> None:
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultFailure,
        )

        result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
            UpgradeProjectSchemaRequest(project_id="not-loaded")
        )

        assert isinstance(result, UpgradeProjectSchemaResultFailure)
        assert "not loaded" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_upgrade_future_major_is_refused_not_downgraded(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        # The load path forward-compat-accepts an unknown future major; the upgrade handler must
        # NOT restamp it DOWN to the (older) latest, which would be a silent schema downgrade.
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultFailure,
        )

        future_yaml = 'project_template_schema_version: "2.0.0"\nname: FromTheFuture\n'
        project_id = await self._load(project_manager_with_empty_config, tmp_path, future_yaml)

        result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
            UpgradeProjectSchemaRequest(project_id=project_id)
        )

        assert isinstance(result, UpgradeProjectSchemaResultFailure)
        assert "is not an older major than the latest" in str(result.result_details)
        # The on-disk file is untouched (no downgrade).
        assert "2.0.0" in (tmp_path / "griptape-nodes-project.yml").read_text()

    @pytest.mark.asyncio
    async def test_upgrade_malformed_version_fails_gracefully(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        # The load path tolerates a malformed version, so the upgrade handler must not raise on
        # one -- it returns a failure result instead of crashing the request dispatch.
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultFailure,
        )

        bad_yaml = 'project_template_schema_version: "not-a-version"\nname: Garbage\n'
        project_id = await self._load(project_manager_with_empty_config, tmp_path, bad_yaml)

        result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
            UpgradeProjectSchemaRequest(project_id=project_id)
        )

        assert isinstance(result, UpgradeProjectSchemaResultFailure)

    async def _load_at(self, pm: ProjectManager, project_dir: Path, yaml_text: str) -> str:
        """Load a project from its own directory and return its registry id.

        Distinct from _load (which uses a single fixed path) so a parent and child can be loaded at
        separate dirs and linked by parent_project_id.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        project_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240
        project_path = project_dir / "griptape-nodes-project.yml"
        project_path.write_text(yaml_text)
        result = await pm._load_and_cache_project_template(project_path, persist_path=False)
        assert isinstance(result, LoadProjectTemplateResultSuccess)
        return next(
            pid
            for pid, info in pm._successfully_loaded_project_templates.items()
            if info.project_file_path == canonicalize_for_identity(project_path)
        )

    @pytest.mark.asyncio
    async def test_upgrade_child_with_older_major_parent_is_refused(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        # A child re-stamped to the latest major but merged onto a still-v0 parent would keep the
        # old-major defaults for every un-overridden field while its version label says v1. Refuse it
        # (upgrade the parent first) rather than report a hollow success.
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultFailure,
        )

        parent_id = await self._load_at(
            project_manager_with_empty_config,
            tmp_path / "parent",
            'project_template_schema_version: "0.5.1"\nname: Parent\nid: parent-id\n',
        )
        child_id = await self._load_at(
            project_manager_with_empty_config,
            tmp_path / "child",
            f'project_template_schema_version: "0.5.1"\nname: Child\nid: child-id\nparent_project_id: "{parent_id}"\n',
        )

        result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
            UpgradeProjectSchemaRequest(project_id=child_id)
        )

        assert isinstance(result, UpgradeProjectSchemaResultFailure)
        assert "parent" in str(result.result_details).lower()
        # The child's on-disk file is untouched (not re-stamped to a version its layout doesn't match).
        assert '"0.5.1"' in (tmp_path / "child" / "griptape-nodes-project.yml").read_text()

    @pytest.mark.asyncio
    async def test_upgrade_child_succeeds_once_parent_is_new_major(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        # With the parent already on the latest major, the child's merge base is new-major, so the
        # child CAN adopt the new defaults -- the upgrade succeeds.
        from griptape_nodes.common.project_templates import ProjectTemplate
        from griptape_nodes.retained_mode.events.project_events import (
            UpgradeProjectSchemaRequest,
            UpgradeProjectSchemaResultSuccess,
        )

        latest = ProjectTemplate.LATEST_SCHEMA_VERSION
        parent_id = await self._load_at(
            project_manager_with_empty_config,
            tmp_path / "parent",
            f'project_template_schema_version: "{latest}"\nname: Parent\nid: parent-id\n',
        )
        child_id = await self._load_at(
            project_manager_with_empty_config,
            tmp_path / "child",
            f'project_template_schema_version: "0.5.1"\nname: Child\nid: child-id\nparent_project_id: "{parent_id}"\n',
        )

        written: dict[str, str] = {}
        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.write_text = lambda content: written.update(yaml=content)
            mock_file_cls.return_value = mock_file_instance
            result = await project_manager_with_empty_config.on_upgrade_project_schema_request(
                UpgradeProjectSchemaRequest(project_id=child_id)
            )

        assert isinstance(result, UpgradeProjectSchemaResultSuccess)
        assert result.new_schema_version == latest
        assert f'"project_template_schema_version": "{latest}"' in written["yaml"]


class TestLoadSystemDefaults:
    """Test _load_system_defaults uses resolved workspace path for project_base_dir."""

    def test_project_base_dir_uses_resolved_workspace_path(
        self, project_manager_with_empty_config: ProjectManager
    ) -> None:
        """Test that _load_system_defaults uses config_manager.workspace_path (resolved) for project_base_dir.

        This ensures project_base_dir matches the resolved paths used for macro resolution,
        preventing workspace-internal files from being treated as external.
        """
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        resolved_path = Path("/Users/testuser/GriptapeNodes")
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = resolved_path

        project_manager_with_empty_config._load_system_defaults()

        project_info = project_manager_with_empty_config._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY]
        assert project_info.project_base_dir == resolved_path

    def test_project_base_dir_not_raw_config_value(self, project_manager_with_empty_config: ProjectManager) -> None:
        """Test that _load_system_defaults does NOT use the raw config value with ~ for project_base_dir.

        Previously, _load_system_defaults used get_config_value("workspace_directory") which
        returns the raw string (e.g., "~/GriptapeNodes"). This caused a mismatch with resolved
        source paths, making workspace-internal files appear external in preview URL generation.
        """
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        resolved_path = Path("/Users/testuser/GriptapeNodes")
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = resolved_path
        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.return_value = "~/GriptapeNodes"

        project_manager_with_empty_config._load_system_defaults()

        project_info = project_manager_with_empty_config._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY]
        # Should use the resolved path, not the raw config value
        assert project_info.project_base_dir == resolved_path
        assert str(project_info.project_base_dir) != "~/GriptapeNodes"


class TestDecideWorkspace:
    """`decide_workspace` decides a project's workspace-layer dir + override bit read-only.

    Both the live `_activate_project` block and the provisioning preview drive off this
    one decision. `apply_override` is True only for the project_workspaces mapping and the
    auto-default branches (where activation calls set_workspace_override); it is False for
    an env/project-adjacent workspace_directory so the workspace config layer can re-point
    it. The TestProjectManagerProjectWorkspaces matrix guards the live path; this guards the
    decision both paths share.
    """

    @staticmethod
    def _pm_with_project_workspaces(project_workspaces: dict[str, str]) -> ProjectManager:
        mock_config = Mock()
        mock_config.get_config_value.return_value = project_workspaces
        return ProjectManager(Mock(), mock_config, Mock())

    @staticmethod
    def _pm_with_config(
        project_workspaces: dict[str, str],
        configured_root: str | None,
        default_root: str | None = None,
    ) -> ProjectManager:
        """Build a ProjectManager whose config distinguishes the branch-4 reads.

        The single-return _pm_with_project_workspaces helper can't tell apart the
        project_workspaces lookup from the configured-root workspace_directory reads (user_config
        then default_config), which the inheritance branch needs. This keys the mock on
        (key, config_source) instead. `configured_root` is the user_config layer value;
        `default_root` is the default_config fallback the branch reads when user_config is None
        (in production this is always populated by the Settings default).
        """
        mock_config = Mock()

        def fake_get(key: str, *, config_source: str = "merged_config", default: Any = None, **_: Any) -> Any:
            if key == "project_workspaces":
                return project_workspaces
            if key == "workspace_directory" and config_source == "user_config":
                return configured_root
            if key == "workspace_directory" and config_source == "default_config":
                return default_root
            return default

        mock_config.get_config_value.side_effect = fake_get
        return ProjectManager(Mock(), mock_config, Mock())

    @staticmethod
    def _pm_with_chain(
        specs: list[dict[str, Any]],
        *,
        project_workspaces: dict[str, str] | None = None,
        configured_root: str | None = None,
        default_root: str | None = None,
    ) -> ProjectManager:
        """Build a ProjectManager whose registry models an explicit parent chain.

        Each spec is a dict with keys `id` (registry key / parent link target),
        `file` (Path to the project YAML, or None for a file-less project like system
        defaults), `parent_id` (the spec's parent_project_id, or None), and an optional
        `config` dict standing in for that project's adjacent griptape_nodes_config.json.
        The mock `read_config_file` returns a spec's `config` keyed on the directory of
        its file; `get_config_value` resolves project_workspaces and the global
        workspace_directory (user_config then default_config) so the branch-4 walk and
        branch-5 fallback both have realistic inputs.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        project_workspaces = project_workspaces or {}
        mock_config = Mock()

        def fake_get(key: str, *, config_source: str = "merged_config", default: Any = None, **_: Any) -> Any:
            if key == "project_workspaces":
                return project_workspaces
            if key == "workspace_directory" and config_source == "user_config":
                return configured_root
            if key == "workspace_directory" and config_source == "default_config":
                return default_root
            return default

        mock_config.get_config_value.side_effect = fake_get

        dir_to_config: dict[Path, dict] = {
            Path(spec["file"]).parent: spec["config"]
            for spec in specs
            if spec.get("file") is not None and "config" in spec
        }

        def fake_read_config_file(path: Path) -> dict:
            return dir_to_config.get(Path(path).parent, {})

        mock_config.read_config_file.side_effect = fake_read_config_file

        pm = ProjectManager(Mock(), mock_config, Mock())
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        for spec in specs:
            file_path = spec.get("file")
            base_dir = Path(file_path).parent if file_path is not None else Path("/")
            template = DEFAULT_PROJECT_TEMPLATE.model_copy(
                update={
                    "parent_project_id": spec.get("parent_id"),
                    "libraries_dir": spec.get("libraries_dir"),
                    "workspace_dir": spec.get("workspace_dir"),
                }
            )
            pm._successfully_loaded_project_templates[spec["id"]] = ProjectInfo(
                project_id=spec["id"],
                project_file_path=Path(file_path) if file_path is not None else None,
                project_base_dir=base_dir,
                template=template,
                validation=validation,
                parsed_situation_schemas={},
                parsed_directory_schemas={},
            )
        return pm

    def test_project_workspaces_override_wins(self, tmp_path: Path) -> None:
        project_file = tmp_path / "project.yml"
        project_file.touch()
        mapped_workspace = tmp_path / "mapped"

        pm = self._pm_with_project_workspaces({str(project_file): str(mapped_workspace)})
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/ignored/project"},
            env_config={"workspace_directory": "/ignored/env"},
        )

        assert decision.workspace_dir == Path(str(mapped_workspace))
        assert decision.apply_override is True

    def test_project_workspaces_override_by_id_wins(self, tmp_path: Path) -> None:
        """A project_workspaces key may be the project's opaque ID, not just its path."""
        project_file = tmp_path / "project.yml"
        project_file.touch()
        mapped_workspace = tmp_path / "mapped"

        pm = self._pm_with_chain(
            [{"id": "my-guid", "file": project_file, "parent_id": None}],
            project_workspaces={"my-guid": str(mapped_workspace)},
        )
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/ignored/project"},
            env_config={"workspace_directory": "/ignored/env"},
        )

        assert decision.workspace_dir == Path(str(mapped_workspace))
        assert decision.apply_override is True

    def test_project_workspaces_unmatched_id_falls_back_to_path_key(self, tmp_path: Path) -> None:
        """A key that is not a loaded ID is still honored as a project file path."""
        project_file = tmp_path / "project.yml"
        project_file.touch()
        mapped_workspace = tmp_path / "mapped"

        pm = self._pm_with_chain(
            [{"id": "my-guid", "file": project_file, "parent_id": None}],
            project_workspaces={str(project_file): str(mapped_workspace)},
        )
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/ignored/project"},
            env_config={"workspace_directory": "/ignored/env"},
        )

        assert decision.workspace_dir == Path(str(mapped_workspace))
        assert decision.apply_override is True

    def test_env_workspace_wins_over_project_adjacent(self, tmp_path: Path) -> None:
        project_file = tmp_path / "project.yml"
        project_file.touch()

        pm = self._pm_with_project_workspaces({})
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/from/project"},
            env_config={"workspace_directory": "/from/env"},
        )

        assert decision.workspace_dir == Path("/from/env")
        assert decision.apply_override is False

    def test_project_adjacent_workspace_used_when_no_override_or_env(self, tmp_path: Path) -> None:
        project_file = tmp_path / "project.yml"
        project_file.touch()

        pm = self._pm_with_project_workspaces({})
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/from/project"},
            env_config={},
        )

        assert decision.workspace_dir == Path("/from/project")
        assert decision.apply_override is False

    def test_auto_defaults_to_project_dir(self, tmp_path: Path) -> None:
        project_file = tmp_path / "project.yml"
        project_file.touch()

        pm = self._pm_with_config(project_workspaces={}, configured_root=None)
        decision = pm.decide_workspace(project_file, project_config={}, env_config={})

        assert decision.workspace_dir == project_file.parent
        assert decision.apply_override is True

    def test_three_level_inherits_nearest_ancestor_workspace(self, tmp_path: Path) -> None:
        """C inherits B's workspace when B (the nearest ancestor) defines one, not A's."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "config": {"workspace_directory": "/ws/a"}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {"workspace_directory": "/ws/b"}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/ws/b")
        assert decision.apply_override is True

    def test_three_level_skips_to_grandparent_when_parent_has_none(self, tmp_path: Path) -> None:
        """C inherits A's workspace when B (its parent) defines none but A does."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "config": {"workspace_directory": "/ws/a"}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/ws/a")
        assert decision.apply_override is True

    def test_inherits_parent_template_workspace_dir_resolved_against_parent(self, tmp_path: Path) -> None:
        """A child with no workspace_dir inherits the parent's workspace_dir TEMPLATE FIELD.

        Regression: previously the parent-chain walk only read an ancestor's project_workspaces
        override / adjacent config, NOT its workspace_dir template field. A parent that declared only
        workspace_dir (the common self-contained "./" case) was therefore not inheritable, so the
        child fell through to the global workspace and scanned the whole workspace tree for workflows.
        The parent's relative "./" must resolve against the PARENT's dir, not the child's.
        """
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "P", "file": parent_file, "parent_id": None, "workspace_dir": "./", "config": {}},
                {"id": "C", "file": child_file, "parent_id": "P", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(child_file, project_config={}, env_config={})

        # Parent's "./" resolves to the PARENT's dir -- not the child's, not the global default.
        assert decision.workspace_dir == Path(str(canonicalize_for_identity(parent_file.parent)))
        assert decision.workspace_dir != Path(str(canonicalize_for_identity(child_file.parent)))
        assert decision.apply_override is True

    def test_ancestor_template_workspace_dir_beats_its_adjacent_config(self, tmp_path: Path) -> None:
        """On one ancestor, the workspace_dir template field wins over its adjacent config.

        Mirrors branch-0-beats-branch-3 precedence for the active project: an ancestor resolves its
        own workspace the same way whether it is active or inherited-from.
        """
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {
                    "id": "P",
                    "file": parent_file,
                    "parent_id": None,
                    "workspace_dir": "./from-template",
                    "config": {"workspace_directory": "/from/adjacent"},
                },
                {"id": "C", "file": child_file, "parent_id": "P", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(child_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path(str(canonicalize_for_identity(parent_file.parent / "from-template")))
        assert decision.apply_override is True

    def test_skips_to_grandparent_template_workspace_dir(self, tmp_path: Path) -> None:
        """C inherits A's workspace_dir field when B (its parent) declares neither field nor config."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "a" / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "a" / "b" / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "workspace_dir": "./", "config": {}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path(str(canonicalize_for_identity(a_file.parent)))
        assert decision.apply_override is True

    def test_chain_exhausted_uses_global_default(self, tmp_path: Path) -> None:
        """A project derived from the file-less default inherits the global workspace (Jason's case)."""
        c_file = tmp_path / "test" / "griptape-nodes-project.yml"
        c_file.parent.mkdir(parents=True)
        c_file.touch()

        pm = self._pm_with_chain(
            [
                {"id": "<system-defaults>", "file": None, "parent_id": None},
                {"id": "C", "file": c_file, "parent_id": "<system-defaults>", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/global/ws")
        assert decision.apply_override is True

    def test_ancestor_override_mapping_wins(self, tmp_path: Path) -> None:
        """An ancestor keyed in project_workspaces is inherited over its adjacent config."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "config": {"workspace_directory": "/ws/a"}},
                {"id": "C", "file": c_file, "parent_id": "A", "config": {}},
            ],
            project_workspaces={str(a_file): "/mapped/a"},
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/mapped/a")
        assert decision.apply_override is True

    def test_start_project_sidecar_still_wins(self, tmp_path: Path) -> None:
        """C's own project-adjacent workspace_directory (branch 3) wins and the walk never runs."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "config": {"workspace_directory": "/ws/a"}},
                {"id": "C", "file": c_file, "parent_id": "A", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(
            c_file,
            project_config={"workspace_directory": "/explicit/ws"},
            env_config={},
        )

        assert decision.workspace_dir == Path("/explicit/ws")
        assert decision.apply_override is False

    def test_imported_standalone_uses_global_default(self, tmp_path: Path) -> None:
        """A parentless project outside the configured root adopts the global workspace, not its own dir."""
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        project_file = other_dir / "griptape-nodes-project.yml"
        project_file.touch()

        pm = self._pm_with_chain(
            [{"id": "C", "file": project_file, "parent_id": None, "config": {}}],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(project_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/global/ws")
        assert decision.apply_override is True

    def test_cyclic_chain_falls_back_to_global_default(self, tmp_path: Path) -> None:
        """A cyclic parent chain terminates via the visited set and falls back to the global default."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        for f in (a_file, b_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": "B", "config": {}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
            ],
            configured_root="/global/ws",
        )
        decision = pm.decide_workspace(a_file, project_config={}, env_config={})

        assert decision.workspace_dir == Path("/global/ws")
        assert decision.apply_override is True

    def test_global_default_unset_falls_back_to_own_dir(self, tmp_path: Path) -> None:
        """Chain exhausted AND workspace_directory unset in both layers falls back to the project's own dir."""
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        c_file.parent.mkdir(parents=True)
        c_file.touch()

        pm = self._pm_with_chain(
            [{"id": "C", "file": c_file, "parent_id": None, "config": {}}],
            configured_root=None,
            default_root=None,
        )
        decision = pm.decide_workspace(c_file, project_config={}, env_config={})

        assert decision.workspace_dir == c_file.parent
        assert decision.apply_override is True

    def test_template_workspace_dir_beats_map_and_env(self, tmp_path: Path) -> None:
        """The template's workspace_dir (branch 0) wins over the project_workspaces map AND env."""
        project_file = tmp_path / "project.yml"
        project_file.touch()
        template_ws = tmp_path / "from-template"
        mapped_ws = tmp_path / "from-map"

        pm = self._pm_with_project_workspaces({str(project_file): str(mapped_ws)})
        decision = pm.decide_workspace(
            project_file,
            project_config={"workspace_directory": "/ignored/project"},
            env_config={"workspace_directory": "/ignored/env"},
            template_workspace_dir=str(template_ws),
        )

        assert decision.workspace_dir == Path(str(template_ws))
        assert decision.apply_override is True

    def test_template_workspace_dir_beats_env_alone(self, tmp_path: Path) -> None:
        project_file = tmp_path / "project.yml"
        project_file.touch()
        template_ws = tmp_path / "from-template"

        pm = self._pm_with_project_workspaces({})
        decision = pm.decide_workspace(
            project_file,
            project_config={},
            env_config={"workspace_directory": "/ignored/env"},
            template_workspace_dir=str(template_ws),
        )

        assert decision.workspace_dir == Path(str(template_ws))
        assert decision.apply_override is True


class TestResolveTemplateWorkspaceDir:
    """`_resolve_template_workspace_dir` reduces a raw workspace_dir field to an absolute path.

    It mirrors how parent_project_path is resolved: a per-platform mapping is reduced to the
    active platform's value, a relative path resolves against the project YAML's directory, and
    the result is canonicalized. The raw stored value is never mutated; this only produces the
    resolve-time absolute path passed into the decision ladder as branch 0.
    """

    @staticmethod
    def _pm() -> ProjectManager:
        return ProjectManager(Mock(), Mock(), Mock())

    def test_none_returns_none(self, tmp_path: Path) -> None:
        pm = self._pm()
        assert pm._resolve_template_workspace_dir(None, tmp_path / "project.yml") is None

    def test_absolute_string_is_canonicalized(self, tmp_path: Path) -> None:
        pm = self._pm()
        abs_ws = tmp_path / "workspace"

        result = pm._resolve_template_workspace_dir(str(abs_ws), tmp_path / "project.yml")

        assert result == str(canonicalize_for_identity(abs_ws))

    def test_relative_string_resolves_against_yaml_dir(self, tmp_path: Path) -> None:
        """A relative workspace_dir resolves against the project YAML's own directory."""
        project_file = tmp_path / "proj" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)

        result = self._pm()._resolve_template_workspace_dir("./workspace", project_file)

        assert result == str(canonicalize_for_identity(project_file.parent / "workspace"))

    def test_parent_relative_string_resolves_against_yaml_dir(self, tmp_path: Path) -> None:
        project_file = tmp_path / "proj" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)

        result = self._pm()._resolve_template_workspace_dir("../shared-ws", project_file)

        assert result == str(canonicalize_for_identity(project_file.parent / "../shared-ws"))

    def test_per_platform_selects_active_os(self, tmp_path: Path) -> None:
        from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath

        abs_ws = tmp_path / "active"
        # Set only the current platform's key; default unset so a wrong-key select would be None.
        if sys.platform.startswith("win"):
            per_platform = PerPlatformProjectPath(windows=str(abs_ws))
        elif sys.platform.startswith("darwin"):
            per_platform = PerPlatformProjectPath(darwin=str(abs_ws))
        else:
            per_platform = PerPlatformProjectPath(linux=str(abs_ws))

        result = self._pm()._resolve_template_workspace_dir(per_platform, tmp_path / "project.yml")

        assert result == str(canonicalize_for_identity(abs_ws))

    def test_per_platform_falls_back_to_default(self, tmp_path: Path) -> None:
        from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath

        abs_ws = tmp_path / "default-ws"
        # Only `default` set: select() returns it when no active-platform key matches.
        per_platform = PerPlatformProjectPath(default=str(abs_ws))

        result = self._pm()._resolve_template_workspace_dir(per_platform, tmp_path / "project.yml")

        assert result == str(canonicalize_for_identity(abs_ws))


class TestDecideLibrariesRoot:
    """`decide_libraries_root` decides where a project's libraries install/resolve.

    Branch 0 is the project's own libraries_dir; branch 1 inherits the nearest ancestor's
    libraries_dir resolved against THAT ancestor's dir (so children point at the parent's
    libraries/ tree); None means fall back to the workspace-relative default. It consults ONLY
    the template libraries_dir field, never project_workspaces or adjacent config. Reuses the
    TestDecideWorkspace._pm_with_chain helper, which seeds each spec's template libraries_dir.
    """

    def test_own_libraries_dir_wins(self, tmp_path: Path) -> None:
        """A project's own libraries_dir (branch 0) is used verbatim (already resolved)."""
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        c_file.parent.mkdir(parents=True)
        c_file.touch()
        own = tmp_path / "own-libs"

        pm = TestDecideWorkspace._pm_with_chain(
            [{"id": "C", "file": c_file, "parent_id": None, "libraries_dir": "./own-libs"}],
        )
        result = pm.decide_libraries_root(c_file, template_libraries_dir=str(own))

        assert result == Path(str(own))

    def test_inherits_parent_libraries_dir_resolved_against_parent(self, tmp_path: Path) -> None:
        """A child with no libraries_dir adopts the parent's, resolved against the PARENT's dir."""
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = TestDecideWorkspace._pm_with_chain(
            [
                {"id": "P", "file": parent_file, "parent_id": None, "libraries_dir": "./libraries"},
                {"id": "C", "file": child_file, "parent_id": "P"},
            ],
        )
        result = pm.decide_libraries_root(child_file, template_libraries_dir=None)

        # Resolved against the PARENT's dir, not the child's -- this is what makes sharing work.
        assert result == Path(str(canonicalize_for_identity(parent_file.parent / "libraries")))

    def test_inherits_grandparent_when_parent_has_none(self, tmp_path: Path) -> None:
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = TestDecideWorkspace._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": None, "libraries_dir": "./libraries"},
                {"id": "B", "file": b_file, "parent_id": "A"},
                {"id": "C", "file": c_file, "parent_id": "B"},
            ],
        )
        result = pm.decide_libraries_root(c_file, template_libraries_dir=None)

        assert result == Path(str(canonicalize_for_identity(a_file.parent / "libraries")))

    def test_none_when_no_libraries_dir_in_chain(self, tmp_path: Path) -> None:
        """No libraries_dir anywhere -> None, so the caller falls back to the workspace-relative default."""
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = TestDecideWorkspace._pm_with_chain(
            [
                {"id": "P", "file": parent_file, "parent_id": None},
                {"id": "C", "file": child_file, "parent_id": "P"},
            ],
        )
        assert pm.decide_libraries_root(child_file, template_libraries_dir=None) is None

    def test_cyclic_chain_returns_none(self, tmp_path: Path) -> None:
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        for f in (a_file, b_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = TestDecideWorkspace._pm_with_chain(
            [
                {"id": "A", "file": a_file, "parent_id": "B"},
                {"id": "B", "file": b_file, "parent_id": "A"},
            ],
        )
        assert pm.decide_libraries_root(a_file, template_libraries_dir=None) is None


class TestResolveWorkspaceDirForProjectId:
    """`resolve_workspace_dir_for_project_id` resolves an UNLOADED project's workspace dir.

    It mirrors decide_workspace (sharing the _decide_workspace_pre/post_inheritance helpers) but
    resolves the id -> path and the parent chain from disk so it works for a project absent from the
    live registry. These tests drive the real _build_id_index and
    _inherit_workspace_from_parents_offline, mocking only the _read_overlay I/O seam.
    """

    @staticmethod
    def _resolved(path: str) -> Path:
        """Expand+resolve a path the way resolve_workspace_dir_for_project_id returns it."""
        return Path(path).expanduser().resolve()

    @staticmethod
    def _make_overlay(
        *,
        project_id: str | None,
        parent_id: str | None = None,
        parent_path: str | None = None,
        workspace_dir: str | PerPlatformProjectPath | None = None,
        libraries_dir: str | PerPlatformProjectPath | None = None,
    ) -> ProjectOverlayData:
        """Build a minimal ProjectOverlayData carrying only the id / parent-link / workspace fields the walk reads."""
        from griptape_nodes.common.project_templates.loader import ProjectOverlayData, YAMLLineInfo

        return ProjectOverlayData(
            name="test",
            project_template_schema_version="0.3.2",
            situations={},
            directories={},
            environment={},
            file_extension_directories={},
            description=None,
            parent_project_path=parent_path,
            line_info=YAMLLineInfo(),
            id=project_id,
            parent_project_id=parent_id,
            workspace_dir=workspace_dir,
            libraries_dir=libraries_dir,
        )

    @classmethod
    def _build_pm(  # noqa: PLR0913
        cls,
        specs: list[dict[str, Any]],
        *,
        registered: list[str] | None = None,
        loaded: list[str] | None = None,
        project_workspaces: dict[str, str] | None = None,
        configured_root: str | None = None,
        default_root: str | None = None,
        env_workspace: str | None = None,
    ) -> ProjectManager:
        """Build a ProjectManager whose disk is modeled by specs and config by the keyword args.

        Each spec: `id`, `file` (Path), optional `parent_id` / `parent_path` (its parent link), and
        optional `config` (its adjacent griptape_nodes_config.json). `registered` lists the file
        paths exposed via projects_to_register (the disk scan source); `loaded` lists ids seeded into
        the live registry. `_read_overlay` is mocked to return each spec's overlay keyed by canonical
        path. ConfigManager reads (project_workspaces, global workspace_directory, env, adjacent
        configs) are served from the keyword args so all five decide_workspace branches have inputs.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.files.path_utils import canonicalize_for_identity
        from griptape_nodes.retained_mode.managers.project_manager import (
            PROJECTS_TO_REGISTER_KEY,
            ProjectInfo,
        )

        project_workspaces = project_workspaces or {}
        registered = registered or []
        loaded = loaded or []
        spec_by_id = {spec["id"]: spec for spec in specs}

        mock_config = Mock()

        def fake_get(key: str, *, config_source: str = "merged_config", default: Any = None, **_: Any) -> Any:
            if key == "project_workspaces":
                return project_workspaces
            if key == PROJECTS_TO_REGISTER_KEY:
                return registered
            if key == "workspace_directory" and config_source == "user_config":
                return configured_root
            if key == "workspace_directory" and config_source == "default_config":
                return default_root
            return default

        mock_config.get_config_value.side_effect = fake_get
        mock_config.read_env_config.return_value = (
            {"workspace_directory": env_workspace} if env_workspace is not None else {}
        )

        dir_to_config: dict[Path, dict] = {
            canonicalize_for_identity(Path(spec["file"])).parent: spec.get("config", {}) for spec in specs
        }

        def fake_read_config_file(path: Path) -> dict:
            return dir_to_config.get(Path(path).parent, {})

        mock_config.read_config_file.side_effect = fake_read_config_file

        # The nothing-declared libraries fallback runs the REAL ConfigManager formula over these
        # stubbed layers, so tests assert where libraries actually land instead of re-implementing
        # the math. compute_project_provisioning_config stands in for the merged view with the
        # target's adjacent config, which is the layer these tests vary.
        mock_config.configured_global_workspace_path.return_value = cls._resolved(
            env_workspace or configured_root or default_root or "/global/ws"
        )
        # No workspace-default project file lives there, so the only projects are the specs.
        mock_config.workspace_path = cls._resolved(env_workspace or configured_root or default_root or "/global/ws")
        mock_config.default_libraries_root.side_effect = partial(ConfigManager.default_libraries_root, mock_config)
        mock_config.compute_project_provisioning_config.side_effect = lambda project_dir, _workspace_dir, **_kwargs: (
            dir_to_config.get(Path(project_dir), {})
        )

        path_to_overlay = {
            canonicalize_for_identity(Path(spec["file"])): cls._make_overlay(
                project_id=spec["id"],
                parent_id=spec.get("parent_id"),
                parent_path=spec.get("parent_path"),
                workspace_dir=spec.get("workspace_dir"),
                libraries_dir=spec.get("libraries_dir"),
            )
            for spec in specs
        }
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)

        async def fake_read_overlay(
            project_file_path: Path,
            *,
            record_status: bool = True,  # noqa: ARG001  # accepted to mirror the production keyword call; unused by the stub
        ) -> tuple[ProjectValidationInfo, ProjectOverlayData] | LoadProjectTemplateResultFailure:
            overlay = path_to_overlay.get(canonicalize_for_identity(project_file_path))
            if overlay is None:
                from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure

                return LoadProjectTemplateResultFailure(validation=validation, result_details="not found")
            return validation, overlay

        pm = ProjectManager(Mock(), mock_config, Mock())
        pm._read_overlay = fake_read_overlay  # type: ignore[method-assign]
        pm._resolve_registered_entry_paths = lambda _entries: [  # type: ignore[method-assign]
            canonicalize_for_identity(Path(p)) for p in registered
        ]

        for loaded_id in loaded:
            spec = spec_by_id[loaded_id]
            file_path = canonicalize_for_identity(Path(spec["file"]))
            template = DEFAULT_PROJECT_TEMPLATE.model_copy(
                update={
                    "parent_project_id": spec.get("parent_id"),
                    "workspace_dir": spec.get("workspace_dir"),
                    "libraries_dir": spec.get("libraries_dir"),
                }
            )
            pm._successfully_loaded_project_templates[loaded_id] = ProjectInfo(
                project_id=loaded_id,
                project_file_path=file_path,
                project_base_dir=file_path.parent,
                template=template,
                validation=validation,
                parsed_situation_schemas={},
                parsed_directory_schemas={},
            )
        return pm

    @pytest.mark.asyncio
    async def test_unloaded_no_parent_uses_global_default(self, tmp_path: Path) -> None:
        """An unloaded, parentless project with no explicit workspace adopts the global default."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/global/ws")

    @pytest.mark.asyncio
    async def test_unloaded_project_workspaces_override_wins(self, tmp_path: Path) -> None:
        """A project_workspaces entry keyed on the unloaded project's file path wins (branch 1)."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        mapped = tmp_path / "mapped"

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
            project_workspaces={str(project_file): str(mapped)},
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == mapped.expanduser().resolve()

    @pytest.mark.asyncio
    async def test_unloaded_project_adjacent_workspace_wins(self, tmp_path: Path) -> None:
        """The unloaded project's own adjacent workspace_directory (branch 3) wins over the global default."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        explicit = tmp_path / "explicit"

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {"workspace_directory": str(explicit)}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == explicit.expanduser().resolve()

    @pytest.mark.asyncio
    async def test_unloaded_env_workspace_wins(self, tmp_path: Path) -> None:
        """An env workspace_directory (branch 2) wins over the project-adjacent config."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {"workspace_directory": "/from/project"}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
            env_workspace="/from/env",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/from/env")

    @pytest.mark.asyncio
    async def test_unloaded_template_workspace_dir_wins(self, tmp_path: Path) -> None:
        """An unloaded project's own workspace_dir field (branch 0) beats its adjacent config and the map."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        template_ws = tmp_path / "from-template"
        mapped = tmp_path / "from-map"

        pm = self._build_pm(
            [
                {
                    "id": "C",
                    "file": project_file,
                    "config": {"workspace_directory": "/ignored/project"},
                    "workspace_dir": str(template_ws),
                }
            ],
            registered=[str(project_file)],
            project_workspaces={str(project_file): str(mapped)},
            configured_root="/global/ws",
            env_workspace="/ignored/env",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved(str(canonicalize_for_identity(template_ws)))

    @pytest.mark.asyncio
    async def test_unloaded_relative_template_workspace_dir_resolves_against_yaml(self, tmp_path: Path) -> None:
        """A relative workspace_dir on an unloaded project resolves against the project YAML's directory."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "workspace_dir": "./workspace"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved(str(canonicalize_for_identity(project_file.parent / "workspace")))

    @pytest.mark.asyncio
    async def test_unloaded_child_inherits_legacy_path_parent_workspace(self, tmp_path: Path) -> None:
        """An UNLOADED child with a legacy parent_project_path inherits the parent's workspace from disk."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {"workspace_directory": "/ws/a"}},
                {"id": "C", "file": child_file, "parent_path": str(parent_file), "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/ws/a")

    @pytest.mark.asyncio
    async def test_unloaded_child_inherits_id_parent_via_registered_scan(self, tmp_path: Path) -> None:
        """An unloaded child with a parent_project_id resolves the parent through the projects_to_register scan."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {"workspace_directory": "/ws/a"}},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/ws/a")

    @pytest.mark.asyncio
    async def test_unresolvable_id_returns_none(self, tmp_path: Path) -> None:
        """An id present in neither the registry nor projects_to_register, and not a file path, returns None."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("does-not-exist")

        assert result is None

    @pytest.mark.asyncio
    async def test_matches_decide_workspace_for_loaded_project(self, tmp_path: Path) -> None:
        """Parity: for a LOADED project the offline resolver equals decide_workspace's workspace_dir."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {"workspace_directory": "/ws/a"}},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            loaded=["A", "C"],
            configured_root="/global/ws",
        )

        from griptape_nodes.files.path_utils import canonicalize_for_identity

        child_canonical = canonicalize_for_identity(child_file)
        live_decision = pm.decide_workspace(child_canonical, project_config={}, env_config={})
        offline_result = await pm.resolve_workspace_dir_for_project_id("C")

        assert offline_result == self._resolved(str(live_decision.workspace_dir))
        assert offline_result == self._resolved("/ws/a")

    @pytest.mark.asyncio
    async def test_unloaded_child_inherits_parent_template_workspace_dir(self, tmp_path: Path) -> None:
        """Offline: an unloaded child inherits the parent's workspace_dir TEMPLATE FIELD from disk.

        Offline analogue of the live regression: the parent declares only workspace_dir "./" (no
        adjacent config, no project_workspaces), and the child must inherit it resolved against the
        PARENT's dir, not fall through to the global workspace.
        """
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "P", "file": parent_file, "workspace_dir": "./", "config": {}},
                {"id": "C", "file": child_file, "parent_id": "P", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved(str(canonicalize_for_identity(parent_file.parent)))

    @pytest.mark.asyncio
    async def test_matches_decide_workspace_for_template_field_inheritance(self, tmp_path: Path) -> None:
        """Parity: live and offline agree when the child inherits the parent's workspace_dir field."""
        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "P", "file": parent_file, "workspace_dir": "./", "config": {}},
                {"id": "C", "file": child_file, "parent_id": "P", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            loaded=["P", "C"],
            configured_root="/global/ws",
        )

        child_canonical = canonicalize_for_identity(child_file)
        live_decision = pm.decide_workspace(child_canonical, project_config={}, env_config={})
        offline_result = await pm.resolve_workspace_dir_for_project_id("C")

        assert offline_result == self._resolved(str(live_decision.workspace_dir))
        assert offline_result == self._resolved(str(canonicalize_for_identity(parent_file.parent)))

    @pytest.mark.asyncio
    async def test_unloaded_skips_to_grandparent_workspace(self, tmp_path: Path) -> None:
        """Offline multi-hop: C inherits A's workspace when B (its parent) declares none but A does."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": a_file, "config": {"workspace_directory": "/ws/a"}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            registered=[str(a_file), str(b_file), str(c_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/ws/a")

    @pytest.mark.asyncio
    async def test_unloaded_cyclic_chain_falls_back_to_global_default(self, tmp_path: Path) -> None:
        """Offline: a cyclic parent chain terminates via the visited set and uses the global default."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        for f in (a_file, b_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": a_file, "parent_id": "B", "config": {}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(a_file), str(b_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("A")

        assert result == self._resolved("/global/ws")

    @pytest.mark.asyncio
    async def test_unloaded_unreadable_ancestor_fails_closed_to_global_default(self, tmp_path: Path) -> None:
        """Offline: an unreadable ancestor YAML mid-chain stops the walk (fail-closed), using the default.

        C -> B (readable, no workspace) -> A (file exists but overlay unreadable). The walk reads B,
        finds no workspace, follows the legacy link to A, and A's overlay read fails -> the walk
        returns None and the resolver falls back to the global default. An unreadable project YAML is
        not a valid chain link; this pins the accepted fail-closed behavior of the shared walker.
        """
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        # A is present on disk (so the legacy link resolves) but absent from specs, so its overlay
        # read returns a failure -- modeling an unreadable/corrupt project YAML.
        pm = self._build_pm(
            [
                {"id": "B", "file": b_file, "parent_path": str(a_file), "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            registered=[str(b_file), str(c_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/global/ws")

    @pytest.mark.asyncio
    async def test_unloaded_unreadable_ancestor_with_config_workspace_fails_closed(self, tmp_path: Path) -> None:
        """Offline: an unreadable ancestor is skipped even when it declares a workspace via config.

        C -> B (readable, no workspace) -> A (file exists but overlay unreadable, yet A carries a
        project_workspaces override). The shared walker requires A's overlay to be readable to probe
        it, so A is dropped and the resolver falls back to the global default. This differs from the
        pre-dedupe offline workspace walk, which probed A's config workspace (an override read never
        touches the overlay) before requiring A's own overlay to load, and so would have inherited
        A's override. Fail-closed here matches the live walk and the offline libraries walk, which
        already treat an unloadable ancestor as a broken chain link. Pins the accepted behavior.
        """
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        # A is present on disk (so the legacy link resolves) and carries a project_workspaces override,
        # but is absent from specs so its overlay read fails -- modeling an unreadable/corrupt YAML.
        pm = self._build_pm(
            [
                {"id": "B", "file": b_file, "parent_path": str(a_file), "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            registered=[str(b_file), str(c_file)],
            project_workspaces={str(a_file): "/ws/a"},
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/global/ws")

    @pytest.mark.asyncio
    async def test_read_overlay_record_status_false_does_not_record_failures(self, tmp_path: Path) -> None:
        """A read-only probe (record_status=False) must not inject phantom failed-load entries.

        _read_overlay's failure branches record into _registered_template_status, which
        ListProjectTemplatesRequest surfaces as failed_to_load. The offline workspace resolver
        probes files it may not be able to read, so it must not pollute that map.
        """
        from unittest.mock import patch

        from griptape_nodes.retained_mode.events.os_events import FileIOFailureReason, ReadFileResultFailure

        missing_file = tmp_path / "gone" / "griptape-nodes-project.yml"

        pm = ProjectManager(Mock(), Mock(), Mock())

        read_failure = ReadFileResultFailure(
            failure_reason=FileIOFailureReason.FILE_NOT_FOUND, result_details="not found"
        )
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            mock_engine.ahandle_request = AsyncMock(return_value=read_failure)

            probe = await pm._read_overlay(missing_file, record_status=False)
            assert missing_file not in pm._registered_template_status

            recorded = await pm._read_overlay(missing_file)
            assert missing_file in pm._registered_template_status

        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure

        assert isinstance(probe, LoadProjectTemplateResultFailure)
        assert isinstance(recorded, LoadProjectTemplateResultFailure)

    @pytest.mark.asyncio
    async def test_unloaded_workspace_dir_expands_env_var_before_anchoring(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An env var in workspace_dir expands BEFORE the relative/absolute decision, so it lands where declared.

        `Path("${VAR}/ws").is_absolute()` is False, so deciding absoluteness first would join the
        whole thing onto the project directory and hand back a path with a literal `${VAR}` component
        in it. Expansion has to come first.
        """
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        env_root = tmp_path / "env-root"
        monkeypatch.setenv("GTN_TEST_WS", str(env_root))

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "workspace_dir": "${GTN_TEST_WS}/ws"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved(str(env_root / "ws"))
        assert "GTN_TEST_WS" not in str(result)

    @pytest.mark.asyncio
    async def test_unloaded_workspace_dir_with_unset_env_var_answers_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unset env var in workspace_dir answers None -- not a fallback, not a literal path.

        The value cannot be resolved, so there is no honest workspace to report: activation refuses
        such a project rather than falling through, so answering the global default here would name
        a path the project will never use. (Creating a directory literally named `${GTN_TEST_WS}`
        under the project would be even worse.) None is the "no hint to show" signal the workspace
        event already defines.
        """
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        monkeypatch.delenv("GTN_TEST_WS", raising=False)

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "workspace_dir": "${GTN_TEST_WS}/ws"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_unloaded_parent_link_expands_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A legacy parent_project_path holding an env var resolves, so inheritance follows the link."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()
        parent_ws = tmp_path / "parent-ws"
        monkeypatch.setenv("GTN_TEST_PARENT", str(parent_file.parent))

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "workspace_dir": str(parent_ws)},
                {
                    "id": "C",
                    "file": child_file,
                    "parent_path": "${GTN_TEST_PARENT}/griptape-nodes-project.yml",
                    "config": {},
                },
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved(str(parent_ws))

    @pytest.mark.asyncio
    async def test_unloaded_parent_link_with_unset_env_var_reports_no_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unresolvable parent_project_path is no link at all, not a bogus child-relative path.

        Anchoring the unexpanded value would produce `<child_dir>/${GTN_TEST_PARENT}/...`, which
        matches no project on disk -- the same dead end, but reached by inventing a path. The child
        therefore falls back to the global default instead of inheriting anything.
        """
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()
        monkeypatch.delenv("GTN_TEST_PARENT", raising=False)

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "workspace_dir": str(tmp_path / "parent-ws")},
                {
                    "id": "C",
                    "file": child_file,
                    "parent_path": "${GTN_TEST_PARENT}/griptape-nodes-project.yml",
                    "config": {},
                },
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_workspace_dir_for_project_id("C")

        assert result == self._resolved("/global/ws")


class TestResolveLibrariesRootForProjectId(TestResolveWorkspaceDirForProjectId):
    """`resolve_libraries_root_for_project_id` resolves an UNLOADED project's libraries root.

    Offline analogue of decide_libraries_root, used by the provisioning preview. Unlike the workspace
    resolver it consults ONLY the project-template libraries_dir field (branch 0) and the nearest
    ancestor's libraries_dir walked from disk (branch 1); there is no project_workspaces / env /
    adjacent-config input. Returns None when no libraries_dir is declared anywhere in the chain, so the
    caller falls back to the workspace-relative libraries directory. Reuses the disk/config modeling
    from TestResolveWorkspaceDirForProjectId (the specs now also carry an optional `libraries_dir`),
    driving the real _build_id_index and _inherit_libraries_dir_from_parents_offline.
    """

    @staticmethod
    def _canonical(path: Path) -> Path:
        """Canonicalize the way _resolve_template_libraries_dir returns its result."""
        return canonicalize_for_identity(path)

    @pytest.mark.asyncio
    async def test_unloaded_no_libraries_dir_returns_none(self, tmp_path: Path) -> None:
        """A parentless project with no libraries_dir returns None (caller uses the workspace default)."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_unloaded_own_libraries_dir_wins(self, tmp_path: Path) -> None:
        """A project's own libraries_dir field (branch 0) is returned, canonicalized."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        own_libs = tmp_path / "my-libs"

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": str(own_libs)}],
            registered=[str(project_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(own_libs)

    @pytest.mark.asyncio
    async def test_unloaded_relative_libraries_dir_resolves_against_yaml(self, tmp_path: Path) -> None:
        """A relative libraries_dir resolves against the project YAML's directory, not the cwd."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "./libraries"}],
            registered=[str(project_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(project_file.parent / "libraries")

    @pytest.mark.asyncio
    async def test_unloaded_child_inherits_id_parent_libraries_dir(self, tmp_path: Path) -> None:
        """A child with no own libraries_dir inherits the parent's (branch 1), resolved against the PARENT dir.

        This is the library-sharing case: the child declares a workspace_dir of its own but points at
        the parent's libraries/ tree, so a library declared on the parent is reused rather than
        re-downloaded per child.
        """
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "libraries_dir": "./shared-libs"},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}, "workspace_dir": "./ws"},
            ],
            registered=[str(parent_file), str(child_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(parent_file.parent / "shared-libs")

    @pytest.mark.asyncio
    async def test_unloaded_own_libraries_dir_beats_inherited(self, tmp_path: Path) -> None:
        """A child's own libraries_dir (branch 0) wins over an inherited one (branch 1)."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "libraries_dir": "./parent-libs"},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}, "libraries_dir": "./child-libs"},
            ],
            registered=[str(parent_file), str(child_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(child_file.parent / "child-libs")

    @pytest.mark.asyncio
    async def test_unresolvable_id_returns_none(self, tmp_path: Path) -> None:
        """An id present nowhere, and not a file path, returns None."""
        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "./libs"}],
            registered=[str(project_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("does-not-exist")

        assert result is None

    @pytest.mark.asyncio
    async def test_matches_decide_libraries_root_for_loaded_project(self, tmp_path: Path) -> None:
        """Parity: for a LOADED child the offline resolver equals decide_libraries_root's value."""
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "libraries_dir": "./shared-libs"},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            loaded=["A", "C"],
        )

        child_canonical = canonicalize_for_identity(child_file)
        # The child declares no own libraries_dir, so branch 0 passes None and the live walk (branch 1)
        # resolves the parent's value; the offline resolver must reach the same path.
        live_decision = pm.decide_libraries_root(child_canonical, template_libraries_dir=None)
        offline_result = await pm.resolve_libraries_root_for_project_id("C")

        assert live_decision is not None
        assert offline_result == live_decision
        assert offline_result == self._canonical(parent_file.parent / "shared-libs")

    @pytest.mark.asyncio
    async def test_offline_walk_reads_each_node_overlay_once(self, tmp_path: Path) -> None:
        """The shared offline walker reads each chain node's overlay exactly once.

        Regression guard for the fixed double-read: the previous libraries walk read each parent
        overlay twice per hop (once to probe libraries_dir, once next iteration for its parent link).
        The shared single-read walker must read each node once. This measures the walker in isolation
        (id-index built first, before the counter is installed) so it does not conflate the walk with
        _build_id_index's disk scan or the caller's branch-0 own-overlay read. Uses a 3-level
        chain where the top ancestor supplies the libraries_dir, so the walk visits every node.
        """
        grand_file = tmp_path / "g" / "griptape-nodes-project.yml"
        parent_file = tmp_path / "a" / "griptape-nodes-project.yml"
        child_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (grand_file, parent_file, child_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "G", "file": grand_file, "config": {}, "libraries_dir": "./shared-libs"},
                {"id": "A", "file": parent_file, "parent_id": "G", "config": {}},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(grand_file), str(parent_file), str(child_file)],
        )

        # Build the id-index up front so its disk scan is not counted; the counter measures only the
        # walker's own reads.
        id_index = await pm._build_id_index()
        child_canonical = canonicalize_for_identity(child_file)

        read_counts: dict[Path, int] = {}
        inner_read_overlay = pm._read_overlay

        async def counting_read_overlay(
            project_file_path: Path,
            *,
            record_status: bool = True,
        ) -> tuple[ProjectValidationInfo, ProjectOverlayData] | LoadProjectTemplateResultFailure:
            key = canonicalize_for_identity(project_file_path)
            read_counts[key] = read_counts.get(key, 0) + 1
            return await inner_read_overlay(project_file_path, record_status=record_status)

        pm._read_overlay = counting_read_overlay  # type: ignore[method-assign]

        def probe(node_path: Path, overlay: ProjectOverlayData) -> ResolvedProjectPath:
            return pm._resolve_template_path_field(overlay.libraries_dir, node_path, "libraries_dir")

        result = await pm._nearest_ancestor_value_offline(child_canonical, id_index, probe)

        # Only G declares a libraries_dir, so reaching its value proves the walk ran the full chain.
        assert result.value == str(self._canonical(grand_file.parent / "shared-libs"))
        assert result.incomplete_reason is None
        # The walk visits C (start), A, G -- each overlay read exactly once, none twice.
        assert read_counts, "expected the walk to read at least one overlay"
        assert max(read_counts.values()) == 1, f"a node overlay was read more than once: {read_counts}"

    @pytest.mark.asyncio
    async def test_unloaded_cyclic_chain_returns_none_libraries(self, tmp_path: Path) -> None:
        """Offline libraries: a cyclic parent chain terminates via the visited set and returns None."""
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        for f in (a_file, b_file):
            f.parent.mkdir(parents=True)
            f.touch()

        # Neither declares a libraries_dir, and they point at each other: the walk must not loop.
        pm = self._build_pm(
            [
                {"id": "A", "file": a_file, "parent_id": "B", "config": {}},
                {"id": "B", "file": b_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(a_file), str(b_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("A")

        assert result is None

    @pytest.mark.asyncio
    async def test_unloaded_unreadable_ancestor_returns_none_libraries(self, tmp_path: Path) -> None:
        """Offline libraries: an unreadable ancestor YAML mid-chain stops the walk (fail-closed -> None).

        C -> B (readable, no libraries_dir) -> A (file exists but overlay unreadable). Since no
        readable node in the chain declares a libraries_dir, the resolver returns None and the caller
        falls back to the workspace-relative libraries default.
        """
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        # A exists on disk (legacy link resolves) but is absent from specs -> its overlay read fails.
        pm = self._build_pm(
            [
                {"id": "B", "file": b_file, "parent_path": str(a_file), "config": {}},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            registered=[str(b_file), str(c_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_unloaded_readable_ancestor_before_unreadable_still_found_libraries(self, tmp_path: Path) -> None:
        """Offline libraries: a nearer readable ancestor's libraries_dir wins before an unreadable one is reached.

        C -> B (readable, declares libraries_dir) -> A (unreadable). The walk finds B's value and
        never needs to read A, so fail-closed does not mask a legitimately inherited value.
        """
        a_file = tmp_path / "a" / "griptape-nodes-project.yml"
        b_file = tmp_path / "b" / "griptape-nodes-project.yml"
        c_file = tmp_path / "c" / "griptape-nodes-project.yml"
        for f in (a_file, b_file, c_file):
            f.parent.mkdir(parents=True)
            f.touch()

        pm = self._build_pm(
            [
                {"id": "B", "file": b_file, "parent_path": str(a_file), "config": {}, "libraries_dir": "./b-libs"},
                {"id": "C", "file": c_file, "parent_id": "B", "config": {}},
            ],
            registered=[str(b_file), str(c_file)],
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(b_file.parent / "b-libs")


class TestLibrariesRootPathResolution(TestResolveLibrariesRootForProjectId):
    """How the VALUE in a libraries_dir field becomes a path.

    Same offline resolver as the class above, but exercising the shared path primitives rather than
    the inheritance ladder: `~` and `${VAR}` expansion, the deliberate bare-`$NAME` carve-out, and
    the per-platform `default` key.

    A declared value that cannot produce a path is refused at LOAD time, so a project carrying one
    never reaches these resolvers -- see TestProjectPathFieldValidation. This harness stubs
    `_read_overlay`, which is exactly where that refusal lives, so the fall-through assertions below
    document the resolvers' defense-in-depth behavior rather than a reachable user-facing outcome.
    """

    @staticmethod
    def _write_project(project_file: Path) -> Path:
        """Create a project YAML on disk (its content is supplied via specs, not read from the file)."""
        project_file.parent.mkdir(parents=True, exist_ok=True)
        project_file.touch()
        return project_file

    @pytest.mark.asyncio
    async def test_libraries_dir_expands_env_var_before_anchoring(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An env var in libraries_dir expands BEFORE the relative/absolute decision.

        `Path("${VAR}/libs").is_absolute()` is False, so deciding absoluteness first would anchor the
        whole thing under the project directory -- the bug that made the previous attempt report
        confident wrong paths.
        """
        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")
        env_root = tmp_path / "env-libs-root"
        monkeypatch.setenv("GTN_TEST_LIBS", str(env_root))

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "${GTN_TEST_LIBS}/libs"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(env_root / "libs")
        assert "GTN_TEST_LIBS" not in str(result)

    @pytest.mark.asyncio
    async def test_libraries_dir_expands_home(self, tmp_path: Path) -> None:
        """`~` in libraries_dir expands to the user's home directory, not a literal `~` component."""
        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "~/shared-libs"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(Path.home() / "shared-libs")

    @pytest.mark.asyncio
    async def test_bare_dollar_name_stays_literal(self, tmp_path: Path) -> None:
        """A bare `$NAME` that expands to nothing stays a literal path component.

        Regression guard for the deliberate carve-out: `$Recycle.Bin` is a real directory on Windows,
        and only the unambiguously delimited `${NAME}` / `%NAME%` forms are treated as variables.
        """
        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "$Recycle.Bin/libs"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(project_file.parent / "$Recycle.Bin" / "libs")

    @pytest.mark.asyncio
    async def test_per_platform_default_key_resolves_on_every_platform(self, tmp_path: Path) -> None:
        """A per-platform mapping carrying `default` resolves wherever the OS key is absent.

        This is the portable escape hatch: `%VAR%` only expands on Windows and drive letters mean
        nothing elsewhere, so a mapping that names one OS explicitly should also say what the others
        get. Omitting `default` is what makes a platform gap a load error.
        """
        from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath

        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")
        other_os = tmp_path / "other-os-libs"
        shared = tmp_path / "default-libs"
        # Name a platform we are NOT on, plus a default -- the default is what must be selected.
        if sys.platform.startswith("win"):
            per_platform = PerPlatformProjectPath(linux=str(other_os), default=str(shared))
        else:
            per_platform = PerPlatformProjectPath(windows=str(other_os), default=str(shared))

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": per_platform}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result == self._canonical(shared)

    @pytest.mark.asyncio
    async def test_unset_env_var_yields_no_explicit_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unresolvable declaration never becomes a guessed path: the resolver reports None.

        Defense in depth. A project declaring this does not load (see
        TestProjectPathFieldValidation), so the only way to reach the resolver with such a value is
        to bypass the overlay read -- and even then it must not invent `<project_dir>/${GTN_TEST_LIBS}/libs`.
        """
        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")
        monkeypatch.delenv("GTN_TEST_LIBS", raising=False)

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "${GTN_TEST_LIBS}/libs"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_macro_token_yields_no_explicit_root(self, tmp_path: Path) -> None:
        """A `{macro}` token never becomes a literal directory name (defense in depth).

        These fields resolve before the project's runtime state exists, so the macro system does not
        apply to them -- and a directory literally named `{outputs}` is nobody's intent.
        """
        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": "{outputs}/libs"}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_no_value_for_this_platform_yields_no_explicit_root(self, tmp_path: Path) -> None:
        """A per-platform mapping with no entry for this OS and no `default` yields None (defense in depth)."""
        from griptape_nodes.common.project_templates.project_path import PerPlatformProjectPath

        project_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")
        other_os = tmp_path / "other-os-libs"
        # Set only a platform we are NOT running on, so select_project_path finds nothing.
        if sys.platform.startswith("win"):
            per_platform = PerPlatformProjectPath(linux=str(other_os))
        else:
            per_platform = PerPlatformProjectPath(windows=str(other_os))

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}, "libraries_dir": per_platform}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.resolve_libraries_root_for_project_id("C")

        assert result is None

    @pytest.mark.asyncio
    async def test_inherited_value_anchors_to_the_declaring_ancestor(self, tmp_path: Path) -> None:
        """A relative value inherited from a parent anchors to the PARENT's directory, not the child's.

        This is what makes parent and child report the SAME libraries root, which is the whole point
        of inheriting the field: one shared libraries/ tree instead of one download per child.
        """
        parent_file = self._write_project(tmp_path / "a" / "griptape-nodes-project.yml")
        child_file = self._write_project(tmp_path / "c" / "griptape-nodes-project.yml")

        pm = self._build_pm(
            [
                {"id": "A", "file": parent_file, "config": {}, "libraries_dir": "./shared-libs"},
                {"id": "C", "file": child_file, "parent_id": "A", "config": {}},
            ],
            registered=[str(parent_file), str(child_file)],
            configured_root="/global/ws",
        )
        parent_result = await pm.resolve_libraries_root_for_project_id("A")
        child_result = await pm.resolve_libraries_root_for_project_id("C")

        assert child_result == self._canonical(parent_file.parent / "shared-libs")
        assert child_result == parent_result


class TestOnResolveProjectWorkspaceRequest(TestResolveWorkspaceDirForProjectId):
    """on_resolve_project_workspace_request wraps resolve_workspace_dir_for_project_id as an event.

    Reuses the disk/config modeling from TestResolveWorkspaceDirForProjectId so the handler is tested
    against the real resolver, not a stub.
    """

    @pytest.mark.asyncio
    async def test_resolves_fallback_workspace_for_undeclared_project(self, tmp_path: Path) -> None:
        """A project with no declared workspace_dir resolves to the fallback ladder value (success)."""
        from griptape_nodes.retained_mode.events.project_events import (
            ResolveProjectWorkspaceRequest,
            ResolveProjectWorkspaceResultSuccess,
        )

        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.on_resolve_project_workspace_request(ResolveProjectWorkspaceRequest(project_id="C"))

        assert isinstance(result, ResolveProjectWorkspaceResultSuccess)
        assert result.workspace_dir == str(self._resolved("/global/ws"))

    @pytest.mark.asyncio
    async def test_declared_workspace_dir_flows_through_handler(self, tmp_path: Path) -> None:
        """A declared workspace_dir (branch 0) is the resolved value the handler returns."""
        from griptape_nodes.retained_mode.events.project_events import (
            ResolveProjectWorkspaceRequest,
            ResolveProjectWorkspaceResultSuccess,
        )

        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()
        declared = tmp_path / "declared-ws"

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "workspace_dir": str(declared), "config": {}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.on_resolve_project_workspace_request(ResolveProjectWorkspaceRequest(project_id="C"))

        assert isinstance(result, ResolveProjectWorkspaceResultSuccess)
        assert result.workspace_dir == str(declared.expanduser().resolve())

    @pytest.mark.asyncio
    async def test_unresolvable_id_returns_success_with_none(self, tmp_path: Path) -> None:
        """An id that maps to no readable file is a success carrying workspace_dir=None (no hint)."""
        from griptape_nodes.retained_mode.events.project_events import (
            ResolveProjectWorkspaceRequest,
            ResolveProjectWorkspaceResultSuccess,
        )

        project_file = tmp_path / "c" / "griptape-nodes-project.yml"
        project_file.parent.mkdir(parents=True)
        project_file.touch()

        pm = self._build_pm(
            [{"id": "C", "file": project_file, "config": {}}],
            registered=[str(project_file)],
            configured_root="/global/ws",
        )
        result = await pm.on_resolve_project_workspace_request(
            ResolveProjectWorkspaceRequest(project_id="does-not-exist")
        )

        assert isinstance(result, ResolveProjectWorkspaceResultSuccess)
        assert result.workspace_dir is None


class TestProjectManagerProjectWorkspaces:
    """Test ProjectManager project_workspaces lookup in on_set_current_project_request."""

    @staticmethod
    def _simulate_library_config_change_on_project_load(mock_config: Mock) -> None:
        """Make activating the project change its merged library config.

        Library reload is now gated on `library_config_changed`: loading the
        project-adjacent config layer is what changes the merged
        `libraries_to_register`, so tests that want the reload to fire must model
        that. `get_config_value` returns a base library list that grows once
        `load_project_config` runs, and passes other keys through with their
        default.
        """
        from griptape_nodes.retained_mode.managers.settings import (
            LIBRARIES_TO_DOWNLOAD_KEY,
            LIBRARIES_TO_REGISTER_KEY,
            REQUIRES_ENGINE_KEY,
        )

        state = {"libraries": ["base-lib"]}

        def get_config_value(key: str, *_args: object, default: object = None, **_kwargs: object) -> object:
            if key == LIBRARIES_TO_REGISTER_KEY:
                return list(state["libraries"])
            if key == LIBRARIES_TO_DOWNLOAD_KEY:
                return []
            if key == REQUIRES_ENGINE_KEY:
                return None
            if key == "workspace_directory":
                return None
            return default if default is not None else {}

        def load_project_config(_project_dir: object) -> None:
            state["libraries"] = ["base-lib", "project-lib"]

        mock_config.get_config_value.side_effect = get_config_value
        mock_config.load_project_config.side_effect = load_project_config

    @staticmethod
    def _config_for_workspace_lookup(
        mock_config: Mock, project_workspaces: dict[str, str], workspace_path: Path
    ) -> None:
        """Configure a mock config for activation tests that exercise workspace lookup.

        Returns `project_workspaces` for that key and each call's `default`
        otherwise, so `_snapshot_library_config` reads a string `libraries_directory`
        (not the project_workspaces dict) and resolves it against a real
        `workspace_path`.
        """

        def get_config_value(key: str, *_args: object, default: object = None, **_kwargs: object) -> object:
            if key == "project_workspaces":
                return project_workspaces
            return default

        mock_config.get_config_value.side_effect = get_config_value
        mock_config.workspace_path = workspace_path

    def _make_project_manager_with_project(self, project_file_path: Path, mock_config: Mock) -> ProjectManager:
        """Create a ProjectManager with a loaded project template at the given path."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_event_manager = Mock()
        mock_event_manager.evaluate_authorization_checkpoint.return_value = None
        mock_event_manager.abroadcast_app_event = AsyncMock()
        mock_secrets = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        project_id = str(project_file_path)
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_file_path,
            project_base_dir=project_file_path.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._successfully_loaded_project_templates[project_id] = project_info
        return pm

    class _WorkspaceSwitchHarness(NamedTuple):
        """A ProjectManager whose next activation moves the workspace, plus its mocked peers."""

        project_manager: ProjectManager
        engine: MagicMock
        workflow_manager: Mock
        project_id: str

    def _make_workspace_switch_harness(
        self, tmp_path: Path, *, library_config_changes: bool = False
    ) -> _WorkspaceSwitchHarness:
        """Build a ProjectManager whose activation lands in a different workspace.

        `library_config_changes` decides whether the switch also trips
        `library_config_changed`. Leaving it False models a child project that
        inherits its parent's `libraries_dir`, so only the workspace moves.

        The caller supplies `engine.ahandle_request` (nothing is stubbed for it here,
        because what a switch is allowed to dispatch is what these tests assert on) and
        applies the harness with `patch.object(project_manager, "_engine", engine)`.
        """
        project_file = tmp_path / "project.yml"
        project_file.touch()
        new_workspace = tmp_path / "new_workspace"
        new_workspace.mkdir()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        if library_config_changes:
            self._simulate_library_config_change_on_project_load(mock_config)
        else:
            self._config_for_workspace_lookup(mock_config, {}, tmp_path)
        mock_config.workspace_path = str(tmp_path / "old_workspace")

        def move_workspace(_: object, **_kwargs: object) -> None:
            mock_config.workspace_path = str(new_workspace)

        mock_config.set_workspace_override.side_effect = move_workspace

        pm = self._make_project_manager_with_project(project_file, mock_config)
        pm._initialization_complete = True
        cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None

        mock_workflow_manager = Mock()
        mock_workflow_manager.refresh_workflow_registry = AsyncMock(return_value=None)
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        mock_engine.workflow_manager = mock_workflow_manager
        return self._WorkspaceSwitchHarness(pm, mock_engine, mock_workflow_manager, str(project_file))

    @pytest.mark.asyncio
    async def test_project_workspaces_overrides_workspace(self, tmp_path: Path) -> None:
        """Test that a matching project_workspaces entry calls set_workspace_override with the mapped value."""
        project_file = tmp_path / "project.yml"
        project_file.touch()
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {str(project_file.resolve()): str(workspace_dir)}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        # Activation first clears all per-activation layers, then applies the mapped value.
        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_called_once_with(Path(str(workspace_dir)), supplied_by_config=False)
        mock_config.load_workspace_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_project_workspaces_key_resolved_before_lookup(self, tmp_path: Path) -> None:
        """Test that project_workspaces keys are resolved before matching, so symlinks and relative paths work."""
        project_file = tmp_path / "project.yml"
        project_file.touch()
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        # Key uses the unresolved path; the code must resolve both sides before comparing.
        self._config_for_workspace_lookup(mock_config, {str(project_file): str(workspace_dir)}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        # Activation first clears all per-activation layers, then applies the mapped value.
        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_called_once_with(Path(str(workspace_dir)), supplied_by_config=False)
        mock_config.load_workspace_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_project_workspaces_no_match_falls_back_to_project_dir(self, tmp_path: Path) -> None:
        """Test that when no project_workspaces entry matches, set_workspace_override is called with project dir."""
        project_file = tmp_path / "project.yml"
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        # Activation first clears all per-activation layers, then defaults to the project dir.
        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_called_once_with(project_file.parent, supplied_by_config=False)
        mock_config.load_workspace_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_project_workspaces_project_adjacent_config_not_overridden_when_set(self, tmp_path: Path) -> None:
        """Test that no override path is applied when project-adjacent config sets workspace_directory.

        Activation still clears all per-activation layers first (via clear_project_layers),
        but because the project-adjacent config supplies workspace_directory, no override
        path is layered on top of it.
        """
        project_file = tmp_path / "project.yml"
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {"workspace_directory": "/some/shared/workspace"}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_not_called()
        mock_config.load_workspace_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_activation_clears_stale_workspace_override_from_previous_project(self, tmp_path: Path) -> None:
        """Activating a project clears the override a prior activation set via auto-default.

        Regression: a project with no workspace_directory in its config auto-defaults
        the override to its own directory. Switching (or rolling back) to a project
        whose config DOES supply workspace_directory must not inherit that override,
        otherwise the second project loads the first project's workspace config layer.
        Models the lib-fail -> rollback-to-pinned-project sequence.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        auto_default_file = tmp_path / "auto_default" / "project.yml"
        auto_default_file.parent.mkdir()
        auto_default_file.touch()
        pinned_workspace_file = tmp_path / "pinned" / "project.yml"
        pinned_workspace_file.parent.mkdir()
        pinned_workspace_file.touch()

        mock_config = Mock()
        # First activation: no workspace_directory in project config -> auto-defaults.
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        pm = self._make_project_manager_with_project(auto_default_file, mock_config)
        # Register the second project (which supplies its own workspace_directory).
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        pinned_id = str(pinned_workspace_file)
        pm._successfully_loaded_project_templates[pinned_id] = ProjectInfo(
            project_id=pinned_id,
            project_file_path=pinned_workspace_file,
            project_base_dir=pinned_workspace_file.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation),
            parsed_directory_schemas=pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation),
        )

        # Activate the auto-default project: clears all layers, then sets the override to its own dir.
        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(auto_default_file)))
        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_called_once_with(auto_default_file.parent, supplied_by_config=False)

        # Now the second project supplies its own workspace_directory.
        mock_config.project_config = {"workspace_directory": str(pinned_workspace_file.parent)}
        mock_config.clear_project_layers.reset_mock()
        mock_config.set_workspace_override.reset_mock()

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(pinned_workspace_file)))

        # The stale auto-default override is dropped by clear_project_layers and no path
        # override is re-applied, so the pinned project's own workspace config layer loads.
        mock_config.clear_project_layers.assert_called_once()
        mock_config.set_workspace_override.assert_not_called()

    @pytest.mark.asyncio
    async def test_activation_sets_libraries_root_override_from_inherited_parent(self, tmp_path: Path) -> None:
        """Activating a child pins the libraries root to the parent's dir (the sharing seam).

        End-to-end wiring test for _activate_project's libraries block: activation must walk the
        parent chain (from disk, via _decide_libraries_root_from_disk) and push the result into
        set_libraries_root_override, so resolved_libraries_root() then returns the shared tree. The
        child declares no libraries_dir of its own; the parent declares "./libraries", so the child
        inherits the PARENT's dir. Guards against the override being dropped, ordered wrongly relative
        to clear_project_layers, or fed the wrong value -- none of which the isolated
        libraries-root tests would catch.

        Inheritance is resolved from the on-disk YAML (not the loaded template) so a child's shared
        libraries tree does not depend on whether the parent is loaded; the parent here is present on
        disk / projects_to_register but is deliberately NOT seeded into the live registry, exercising
        the registry-independent path that fixes #5149.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.files.path_utils import canonicalize_for_identity as _canon
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateResultFailure,
            SetCurrentProjectRequest,
        )
        from griptape_nodes.retained_mode.managers.project_manager import PROJECTS_TO_REGISTER_KEY, ProjectInfo

        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        parent_file.parent.mkdir()
        parent_file.touch()
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        child_file.parent.mkdir()
        child_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}

        def get_config_value(key: str, *_args: object, default: object = None, **_kwargs: object) -> object:
            if key == "project_workspaces":
                return {}
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(parent_file), str(child_file)]
            return default

        mock_config.get_config_value.side_effect = get_config_value
        mock_config.workspace_path = tmp_path
        # No adjacent config on any chain node: the parent-workspace walk reads each ancestor's
        # griptape_nodes_config.json, so it must return a real dict (not a Mock).
        mock_config.read_config_file.return_value = {}
        mock_config.read_env_config.return_value = {}

        # Model the on-disk overlays the disk walk reads: parent declares libraries_dir, child
        # declares only its parent link. _read_overlay and the registered-path scan are stubbed
        # so the walk resolves the parent from "disk" without a real ReadFileRequest.
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        path_to_overlay = {
            _canon(parent_file): TestResolveWorkspaceDirForProjectId._make_overlay(
                project_id="P", libraries_dir="./libraries"
            ),
            _canon(child_file): TestResolveWorkspaceDirForProjectId._make_overlay(project_id="C", parent_id="P"),
        }

        async def fake_read_overlay(project_file_path: Path, *, record_status: bool = True) -> object:  # noqa: ARG001
            overlay = path_to_overlay.get(_canon(project_file_path))
            if overlay is None:
                return LoadProjectTemplateResultFailure(validation=validation, result_details="not found")
            return validation, overlay

        # Only the CHILD is loaded into the live registry; the parent is resolved from disk.
        child_template = DEFAULT_PROJECT_TEMPLATE.model_copy(update={"id": "C", "parent_project_id": "P"})
        pm = self._make_project_manager_with_project(child_file, mock_config)
        pm._read_overlay = fake_read_overlay  # type: ignore[method-assign]
        pm._resolve_registered_entry_paths = lambda _entries: [_canon(parent_file), _canon(child_file)]  # type: ignore[method-assign]
        del pm._successfully_loaded_project_templates[str(child_file)]
        pm._successfully_loaded_project_templates["C"] = ProjectInfo(
            project_id="C",
            project_file_path=child_file,
            project_base_dir=child_file.parent,
            template=child_template,
            validation=validation,
            parsed_situation_schemas=pm._parse_situation_macros(child_template.situations, validation),
            parsed_directory_schemas=pm._parse_directory_macros(child_template.directories, validation),
        )

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id="C"))

        # The override is set to the PARENT's libraries dir, resolved against the parent -- not the
        # child's own dir, and not None (which would fall back to the workspace-relative default) --
        # even though the parent is NOT in the live registry.
        mock_config.set_libraries_root_override.assert_called_once_with(
            Path(str(canonicalize_for_identity(parent_file.parent / "libraries")))
        )

    @staticmethod
    def _build_child_pm_with_unloaded_parent(  # noqa: PLR0913
        tmp_path: Path,
        *,
        parent_overlay_kwargs: dict[str, Any],
        child_overlay_kwargs: dict[str, Any] | None = None,
        project_workspaces: dict[str, str] | None = None,
        configured_root: str | None = None,
        child_adjacent_config: dict | None = None,
    ) -> tuple[ProjectManager, Mock, Path, Path]:
        """Build a pm whose child is loaded but whose parent lives only on disk (#5149 setup).

        Models the frozen-worker registry: the child is in the live registry, the parent is
        readable from disk / projects_to_register but NOT loaded. Returns (pm, mock_config,
        parent_file, child_file). The disk walk's _read_overlay and registered-path scan are
        stubbed, so the parent resolves without a real ReadFileRequest.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.files.path_utils import canonicalize_for_identity as _canon
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure
        from griptape_nodes.retained_mode.managers.project_manager import PROJECTS_TO_REGISTER_KEY, ProjectInfo

        parent_file = tmp_path / "parent" / "griptape-nodes-project.yml"
        parent_file.parent.mkdir(parents=True)
        parent_file.touch()
        child_file = tmp_path / "parent" / "child" / "griptape-nodes-project.yml"
        child_file.parent.mkdir(parents=True)
        child_file.touch()

        mock_config = Mock()
        mock_config.project_config = child_adjacent_config or {}
        mock_config.env_config = {}
        mock_config.merged_config = {}

        def get_config_value(
            key: str, *_args: object, default: object = None, config_source: str = "", **_kw: object
        ) -> object:
            if key == "project_workspaces":
                return project_workspaces or {}
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(parent_file), str(child_file)]
            if key == "workspace_directory" and config_source == "user_config":
                return configured_root
            return default

        mock_config.get_config_value.side_effect = get_config_value
        mock_config.workspace_path = tmp_path
        mock_config.read_config_file.return_value = {}
        mock_config.read_env_config.return_value = {}

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        path_to_overlay = {
            _canon(parent_file): TestResolveWorkspaceDirForProjectId._make_overlay(
                project_id="P", **parent_overlay_kwargs
            ),
            _canon(child_file): TestResolveWorkspaceDirForProjectId._make_overlay(
                project_id="C", parent_id="P", **(child_overlay_kwargs or {})
            ),
        }

        async def fake_read_overlay(project_file_path: Path, *, record_status: bool = True) -> object:  # noqa: ARG001
            overlay = path_to_overlay.get(_canon(project_file_path))
            if overlay is None:
                return LoadProjectTemplateResultFailure(validation=validation, result_details="not found")
            return validation, overlay

        child_template = DEFAULT_PROJECT_TEMPLATE.model_copy(
            update={"id": "C", "parent_project_id": "P", **(child_overlay_kwargs or {})}
        )
        mock_event_manager = Mock()
        mock_event_manager.evaluate_authorization_checkpoint.return_value = None
        mock_event_manager.abroadcast_app_event = AsyncMock()
        pm = ProjectManager(mock_event_manager, mock_config, Mock())
        pm._read_overlay = fake_read_overlay  # type: ignore[method-assign]
        pm._resolve_registered_entry_paths = lambda _entries: [_canon(parent_file), _canon(child_file)]  # type: ignore[method-assign]
        pm._successfully_loaded_project_templates["C"] = ProjectInfo(
            project_id="C",
            project_file_path=child_file,
            project_base_dir=child_file.parent,
            template=child_template,
            validation=validation,
            parsed_situation_schemas=pm._parse_situation_macros(child_template.situations, validation),
            parsed_directory_schemas=pm._parse_directory_macros(child_template.directories, validation),
        )
        return pm, mock_config, parent_file, child_file

    @pytest.mark.asyncio
    async def test_activation_child_inherits_unloaded_parent_workspace(self, tmp_path: Path) -> None:
        """#5149 regression: a child inherits its parent's workspace even when the parent is NOT loaded.

        The parent declares workspace_dir "./" (its own dir). With the parent absent from the live
        registry (the frozen-worker state), the old live branch-4 walk missed it and the child fell
        to the global default. The disk walk resolves the parent from projects_to_register, so
        set_workspace_override is called with the PARENT's dir regardless of load state.
        """
        from griptape_nodes.files.path_utils import canonicalize_for_identity as _canon
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        pm, mock_config, parent_file, _child_file = self._build_child_pm_with_unloaded_parent(
            tmp_path,
            parent_overlay_kwargs={"workspace_dir": "./"},
            configured_root="/global/ws",
        )

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id="C"))

        mock_config.set_workspace_override.assert_called_once_with(
            Path(str(_canon(parent_file.parent))), supplied_by_config=False
        )

    @pytest.mark.asyncio
    async def test_activation_child_adjacent_workspace_beats_parent_and_is_unpinned(self, tmp_path: Path) -> None:
        """A child's OWN adjacent workspace_directory (branch 3) wins over parent inheritance and is unpinned.

        Branch 3 must be preserved by the disk path: when the child declares its own
        workspace_directory, no override is applied (apply_override=False) so the workspace config
        layer can re-point workspace_path, and the parent chain is never consulted.
        """
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        pm, mock_config, _parent_file, _child_file = self._build_child_pm_with_unloaded_parent(
            tmp_path,
            parent_overlay_kwargs={"workspace_dir": "./"},
            configured_root="/global/ws",
            child_adjacent_config={"workspace_directory": "/child/explicit/ws"},
        )

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id="C"))

        # Branch 3 is unpinned: no override is layered on top of the adjacent workspace_directory.
        mock_config.set_workspace_override.assert_not_called()

    @pytest.mark.asyncio
    async def test_activation_child_falls_to_global_when_no_ancestor_workspace(self, tmp_path: Path) -> None:
        """No false positive: a child whose (unloaded) parent declares no workspace uses the global default."""
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        pm, mock_config, _parent_file, _child_file = self._build_child_pm_with_unloaded_parent(
            tmp_path,
            parent_overlay_kwargs={},
            configured_root="/global/ws",
        )

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id="C"))

        # Branch 5 pins the RAW configured workspace_directory (canonicalization happens inside the
        # real set_workspace_override, which is mocked here), so assert the unmodified config value.
        # supplied_by_config marks this as the one branch whose pinned value came from a config
        # layer, so ConfigManager keeps reporting that layer as the owner of workspace_directory
        # instead of reporting an unreachable "runtime" layer.
        mock_config.set_workspace_override.assert_called_once_with(Path("/global/ws"), supplied_by_config=True)

    @pytest.mark.asyncio
    async def test_activation_clears_libraries_root_override_when_none_in_chain(self, tmp_path: Path) -> None:
        """Activating a project with no libraries_dir anywhere pins the override to None (fallback).

        The other half of the seam: when decide_libraries_root returns None (no own or inherited
        libraries_dir), activation must still call set_libraries_root_override(None) so a stale
        override from a previously-active sharing project is dropped and resolved_libraries_root()
        falls back to the workspace-relative default.
        """
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        project_file = tmp_path / "solo" / "project.yml"
        project_file.parent.mkdir()
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        # _make_project_manager_with_project registers a bare DEFAULT_PROJECT_TEMPLATE (no libraries_dir).
        pm = self._make_project_manager_with_project(project_file, mock_config)

        await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        mock_config.set_libraries_root_override.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_switch_to_system_defaults_drops_prior_project_library_pins(self, tmp_path: Path) -> None:
        """Switching from a pinned project to system defaults unloads the project's library pins.

        Regression for the config-layer leak: the project-adjacent config layer (which
        carries the pinned `libraries_to_register`) must be dropped on the switch, so the
        merged library config returns to defaults and the reload fires to unload the pins.
        Modeled by tying the pinned library to the project layer: clear_project_layers()
        drops it, load_project_config() adds it. If the unconditional clear regresses, the
        snapshot would still carry the pin, library_config_changed would be False, and the
        reload that unloads it would never fire (the original bug).
        """
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.library_events import ReloadAllLibrariesResultSuccess
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo
        from griptape_nodes.retained_mode.managers.settings import (
            LIBRARIES_TO_DOWNLOAD_KEY,
            LIBRARIES_TO_REGISTER_KEY,
            REQUIRES_ENGINE_KEY,
        )

        pinned_file = tmp_path / "pinned" / "project.yml"
        pinned_file.parent.mkdir()
        pinned_file.touch()

        # The pinned library is present only while the project layer is active. clear_project_layers
        # drops it; load_project_config (re)adds it. Models the project-adjacent config layer.
        state = {"project_layer_active": False}

        def get_config_value(key: str, *_args: object, default: object = None, **_kwargs: object) -> object:
            if key == LIBRARIES_TO_REGISTER_KEY:
                return ["base-lib", "pinned-lib"] if state["project_layer_active"] else ["base-lib"]
            if key == LIBRARIES_TO_DOWNLOAD_KEY:
                return []
            if key == REQUIRES_ENGINE_KEY:
                return None
            if key == "workspace_directory":
                return None
            return default if default is not None else {}

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        mock_config.workspace_path = str(tmp_path)
        mock_config.get_config_value.side_effect = get_config_value
        mock_config.load_project_config.side_effect = lambda _dir: state.update(project_layer_active=True)
        mock_config.clear_project_layers.side_effect = lambda: state.update(project_layer_active=False)

        pm = self._make_project_manager_with_project(pinned_file, mock_config)
        pm._initialization_complete = True

        # Register system defaults (no project file) as a switch target.
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        pm._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation),
            parsed_directory_schemas=pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation),
        )

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(return_value=ReloadAllLibrariesResultSuccess(result_details="ok"))
            mock_engine.workflow_manager = Mock()

            # Activate the pinned project: the project layer adds pinned-lib, firing a reload.
            await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(pinned_file)))
            assert state["project_layer_active"] is True

            mock_engine.ahandle_request.reset_mock()

            # Switch to system defaults: clear_project_layers drops the pinned-lib layer.
            await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=SYSTEM_DEFAULTS_KEY))

        # The prior project's library layer is gone (back to defaults only)...
        assert state["project_layer_active"] is False
        assert mock_config.get_config_value(LIBRARIES_TO_REGISTER_KEY) == ["base-lib"]
        # ...and the reload fired on the switch to actually unload the pinned library.
        mock_engine.ahandle_request.assert_called_once()

    @pytest.mark.asyncio
    async def test_unknown_project_id_is_refused_without_touching_config_layers(self, tmp_path: Path) -> None:
        """An unknown project id is refused before any config layer is disturbed.

        Config must never be left in the cleared, unmerged state. Previously activation
        cleared the layers up front and then remerged via load_configs() to satisfy that.
        But remerging without a project layer promotes the user layer's
        `libraries_to_register` (merge_dicts replaces lists), silently swapping the
        engine's library set for whatever a previous install left behind.

        Refusing before clear_project_layers() runs satisfies the same invariant more
        strongly: nothing is cleared, so nothing needs remerging.
        """
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        # No project file created and no template registered: the id is unknown.
        unknown_file = tmp_path / "unknown.yml"

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, Mock())
        pm._initialization_complete = True

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock()
            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(unknown_file)))

        assert result.failed()
        assert "no loaded project template has that id" in str(result.result_details)

        # The refused id never got a project config layer of its own. (clear_project_layers
        # and load_configs do run, but from the rollback to the previously active project --
        # system defaults here -- which is what leaves the engine in a coherent state.)
        mock_config.load_project_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_refused_switch_rolls_back_to_the_previous_project_layer(self, tmp_path: Path) -> None:
        """Refusing an unknown id restores the project the user was already working in.

        This is the user-visible fix: a switch to an id this engine never loaded used to
        remerge without a project layer, silently swapping the library set for the user
        layer's. Now the failure rolls back, re-establishing the previous project's
        config layer, so its libraries stay in effect.
        """
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        project_file = tmp_path / "current" / "project.yml"
        project_file.parent.mkdir()
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)
        pm._initialization_complete = True
        pm._current_project_id = str(project_file)

        unknown_file = tmp_path / "from-a-previous-install.yml"

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            mock_engine.ahandle_request = AsyncMock()
            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(unknown_file)))

        assert result.failed()

        # Rollback re-established the project the user was in, not a bare defaults remerge.
        mock_config.load_project_config.assert_called_once_with(project_file.parent)
        assert pm._current_project_id == str(project_file)

    @pytest.mark.asyncio
    async def test_initialization_incomplete_skips_reload(self, tmp_path: Path) -> None:
        """When _initialization_complete is False, no library reload or workflow re-registration occurs."""
        from unittest.mock import AsyncMock, patch

        project_file = tmp_path / "project.yml"
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._config_for_workspace_lookup(mock_config, {}, tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)
        # _initialization_complete starts False

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock()
            await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))
            mock_engine.ahandle_request.assert_not_called()
            mock_engine.workflow_manager.refresh_workflow_registry.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialization_complete_same_workspace_reloads_libraries_only(self, tmp_path: Path) -> None:
        """When workspace is unchanged but library config changed, libraries reload without workflow re-registration."""
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.library_events import (
            ReloadAllLibrariesRequest,
            ReloadAllLibrariesResultSuccess,
        )

        project_file = tmp_path / "project.yml"
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._simulate_library_config_change_on_project_load(mock_config)
        # Same workspace before and after
        mock_config.workspace_path = str(tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)
        pm._initialization_complete = True

        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        mock_workflow_manager = Mock()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(return_value=ReloadAllLibrariesResultSuccess(result_details="ok"))
            mock_engine.workflow_manager = mock_workflow_manager

            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        # Only the reload. A library-only switch leaves the workflow open: its registry
        # entry is still keyed against the same workspace.
        dispatched = [type(call.args[0]) for call in mock_engine.ahandle_request.call_args_list]
        assert dispatched == [ReloadAllLibrariesRequest]
        mock_workflow_manager.refresh_workflow_registry.assert_not_called()
        assert not result.altered_workflow_state

    @pytest.mark.asyncio
    async def test_initialization_complete_different_workspace_reloads_and_re_registers(self, tmp_path: Path) -> None:
        """When workspace changes, both library reload and workflow re-registration occur."""
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.library_events import (
            ReloadAllLibrariesRequest,
            ReloadAllLibrariesResultSuccess,
        )
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        harness = self._make_workspace_switch_harness(tmp_path, library_config_changes=True)
        harness.engine.ahandle_request = AsyncMock(return_value=ReloadAllLibrariesResultSuccess(result_details="ok"))

        with patch.object(harness.project_manager, "_engine", harness.engine):
            result = await harness.project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id=harness.project_id)
            )

        # The workflow is closed before the reload; the reload's own clear then finds an
        # empty stack, so the teardown happens exactly once.
        dispatched = [type(call.args[0]) for call in harness.engine.ahandle_request.call_args_list]
        assert dispatched == [ClearAllObjectStateRequest, ReloadAllLibrariesRequest]
        harness.workflow_manager.refresh_workflow_registry.assert_called_once()
        assert result.altered_workflow_state

    @pytest.mark.asyncio
    async def test_workspace_change_closes_the_workflow_without_a_library_reload(self, tmp_path: Path) -> None:
        """A workspace change closes the open workflow even when library config is unchanged.

        The reported case: a child project inherits its parent's `libraries_dir`, so
        `library_config_changed` is False and no library reload runs. The workflow must
        still be closed, because the workspace move re-keys the registry either way.
        """
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.object_events import (
            ClearAllObjectStateRequest,
            ClearAllObjectStateResultSuccess,
        )
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        harness = self._make_workspace_switch_harness(tmp_path)
        harness.engine.ahandle_request = AsyncMock(return_value=ClearAllObjectStateResultSuccess(result_details="ok"))

        with patch.object(harness.project_manager, "_engine", harness.engine):
            result = await harness.project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id=harness.project_id)
            )

        dispatched = [type(call.args[0]) for call in harness.engine.ahandle_request.call_args_list]
        assert dispatched == [ClearAllObjectStateRequest]
        harness.workflow_manager.refresh_workflow_registry.assert_called_once()
        assert result.altered_workflow_state

    @pytest.mark.asyncio
    async def test_workflow_is_closed_before_the_registry_is_re_registered(self, tmp_path: Path) -> None:
        """The teardown runs while its registry entry still exists, so paths still resolve."""
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateResultSuccess
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        order: list[str] = []

        async def record_clear(_request: object) -> object:
            order.append("clear")
            return ClearAllObjectStateResultSuccess(result_details="ok")

        async def record_refresh() -> None:
            order.append("refresh")

        harness = self._make_workspace_switch_harness(tmp_path)
        harness.engine.ahandle_request = AsyncMock(side_effect=record_clear)
        harness.workflow_manager.refresh_workflow_registry = AsyncMock(side_effect=record_refresh)

        with patch.object(harness.project_manager, "_engine", harness.engine):
            await harness.project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id=harness.project_id)
            )

        assert order == ["clear", "refresh"]

    @pytest.mark.asyncio
    async def test_failure_to_close_the_workflow_returns_failure(self, tmp_path: Path) -> None:
        """When the workflow cannot be closed, the registry is left alone and the switch fails.

        The failure still reports `altered_workflow_state`: the teardown pops the context
        before the checks that can fail it, so the workflow is gone regardless, and a client
        told otherwise would keep displaying it.
        """
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateResultFailure
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )

        harness = self._make_workspace_switch_harness(tmp_path)
        harness.engine.ahandle_request = AsyncMock(
            return_value=ClearAllObjectStateResultFailure(result_details="a node refused to release")
        )

        with patch.object(harness.project_manager, "_engine", harness.engine):
            result = await harness.project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id=harness.project_id)
            )

        assert isinstance(result, SetCurrentProjectResultFailure)
        assert result.altered_workflow_state
        harness.workflow_manager.refresh_workflow_registry.assert_not_called()

    @pytest.mark.asyncio
    async def test_library_reload_failure_returns_failure(self, tmp_path: Path) -> None:
        """When library reload fails, SetCurrentProjectResultFailure is returned."""
        from unittest.mock import AsyncMock, patch

        from griptape_nodes.retained_mode.events.library_events import (
            ReloadAllLibrariesResultFailure,
        )

        project_file = tmp_path / "project.yml"
        project_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        self._simulate_library_config_change_on_project_load(mock_config)
        mock_config.workspace_path = str(tmp_path)

        pm = self._make_project_manager_with_project(project_file, mock_config)
        pm._initialization_complete = True

        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReloadAllLibrariesResultFailure(result_details="reload failed")
            )

            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(project_file)))

        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "reload failed" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_failed_activation_rolls_back_to_previous_project(self, tmp_path: Path) -> None:
        """A failed interactive switch re-activates the previously active project."""
        from unittest.mock import patch

        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import _ProjectActivationOutcome

        target_file = tmp_path / "target.yml"
        target_file.touch()
        previous_file = tmp_path / "previous.yml"
        previous_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        mock_config.get_config_value.return_value = {}

        pm = self._make_project_manager_with_project(target_file, mock_config)
        pm._initialization_complete = True
        # A previously active interactive project to roll back to.
        previous_id = str(canonicalize_for_identity(str(previous_file)))
        pm._current_project_id = previous_id

        failure = SetCurrentProjectResultFailure(result_details="engine_version mismatch")
        calls: list[str] = []

        async def fake_activate(project_id: str, *, restoring_previous: bool = False) -> _ProjectActivationOutcome:  # noqa: ARG001
            calls.append(project_id)
            # First call (the requested target) fails; the rollback to previous succeeds.
            if len(calls) == 1:
                return _ProjectActivationOutcome(failure=failure, closed_workflows=False)
            return _ProjectActivationOutcome(failure=None, closed_workflows=False)

        with patch.object(pm, "_activate_project", side_effect=fake_activate):
            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(target_file)))

        target_id = str(canonicalize_for_identity(str(target_file)))
        assert calls == [target_id, previous_id]
        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "engine_version mismatch" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_failed_activation_during_boot_rolls_back_to_the_rest_state(self, tmp_path: Path) -> None:
        """A failure before startup completes re-activates the previous project, the boot rest state.

        During boot the previous project is SYSTEM_DEFAULTS_KEY, and rolling back to it is what
        keeps _current_project_id off the refused project: on_app_initialization_complete reads
        it to decide whether an explicit project was selected, and a leftover id would make it
        skip the system-defaults fallback and finish boot with the failed project current, its
        config layers half-applied. The original failure is still surfaced to the caller.
        """
        from unittest.mock import patch

        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            _ProjectActivationOutcome,
        )

        target_file = tmp_path / "target.yml"
        target_file.touch()

        mock_config = Mock()
        mock_config.project_config = {}
        mock_config.env_config = {}
        mock_config.merged_config = {}
        mock_config.get_config_value.return_value = {}

        pm = self._make_project_manager_with_project(target_file, mock_config)
        # _initialization_complete stays False (boot).
        pm._current_project_id = SYSTEM_DEFAULTS_KEY

        failure = SetCurrentProjectResultFailure(result_details="boot failure")
        calls: list[str] = []

        async def fake_activate(project_id: str, *, restoring_previous: bool = False) -> _ProjectActivationOutcome:  # noqa: ARG001
            calls.append(project_id)
            # First call (the requested target) fails; the rollback to the rest state succeeds.
            if len(calls) == 1:
                return _ProjectActivationOutcome(failure=failure, closed_workflows=False)
            return _ProjectActivationOutcome(failure=None, closed_workflows=False)

        with patch.object(pm, "_activate_project", side_effect=fake_activate):
            result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=str(target_file)))

        target_id = str(canonicalize_for_identity(str(target_file)))
        assert calls == [target_id, SYSTEM_DEFAULTS_KEY]
        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "boot failure" in str(result.result_details)


class TestRegisterProjectPath:
    """Test ProjectManager._register_project_path."""

    def test_register_new_path_appends_to_empty_list(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """A new project_id is appended when the registered list is empty."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = []
        project_manager_with_empty_project_list._register_project_path("/path/to/project.yml")
        cast("Mock", project_manager_with_empty_project_list._config_manager).set_config_value.assert_called_once_with(
            PROJECTS_TO_REGISTER_KEY, ["/path/to/project.yml"]
        )

    def test_register_new_path_appends_to_existing_list(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """A new project_id is appended alongside existing registered paths."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = [
            "/path/to/other.yml"
        ]
        project_manager_with_empty_project_list._register_project_path("/path/to/project.yml")
        cast("Mock", project_manager_with_empty_project_list._config_manager).set_config_value.assert_called_once_with(
            PROJECTS_TO_REGISTER_KEY, ["/path/to/other.yml", "/path/to/project.yml"]
        )

    def test_register_already_present_does_not_modify_list(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """If the project_id is already registered, set_config_value is not called."""
        project_id = "/path/to/project.yml"

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.return_value = [project_id]

            project_manager_with_empty_project_list._register_project_path(project_id)

        mock_config.set_config_value.assert_not_called()

    def test_register_exception_is_swallowed(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """A config manager exception does not propagate out of _register_project_path."""
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.side_effect = RuntimeError("config failure")

            # Should not raise
            project_manager_with_empty_project_list._register_project_path("/path/to/project.yml")


class TestLoadRegisteredProjects:
    """Test ProjectManager._load_registered_projects."""

    VALID_PROJECT_YAML = """\
project_template_schema_version: "0.1.0"
name: Registered Project
situations:
  save_node_output:
    macro: "{outputs}/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
"""

    @pytest.mark.asyncio
    async def test_empty_list_does_nothing(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """An empty projects_to_register list results in no load attempts."""
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.return_value = []

            with patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load:
                await project_manager_with_empty_project_list._load_registered_projects()
                mock_load.assert_not_called()

    @pytest.mark.asyncio
    async def test_none_config_return_does_nothing(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """None from config (treated as empty via 'or []') results in no load attempts."""
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.return_value = None

            with patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load:
                await project_manager_with_empty_project_list._load_registered_projects()
                mock_load.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_loaded_path_is_skipped(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """Paths already in _successfully_loaded_project_templates are not loaded again."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        existing_path = str(tmp_path / "existing.yml")
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = project_manager_with_empty_project_list._parse_situation_macros(
            DEFAULT_PROJECT_TEMPLATE.situations, validation
        )
        directory_schemas = project_manager_with_empty_project_list._parse_directory_macros(
            DEFAULT_PROJECT_TEMPLATE.directories, validation
        )
        project_info = ProjectInfo(
            project_id=existing_path,
            project_file_path=Path(existing_path),
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        project_manager_with_empty_project_list._successfully_loaded_project_templates[existing_path] = project_info

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_config = Mock()
            mock_config.get_config_value.return_value = [existing_path]

            with patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load:
                await project_manager_with_empty_project_list._load_registered_projects()
                mock_load.assert_not_called()

    @pytest.mark.asyncio
    async def test_unloaded_path_is_loaded(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """A path not already in memory gets loaded and added to the template registry."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        project_path = tmp_path / "project.yml"
        yaml_content = self.VALID_PROJECT_YAML

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(project_path)]
            return []  # for _register_project_path's follow-on call

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=yaml_content,
                    file_size=len(yaml_content),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list._load_registered_projects()

        assert str(project_path) in project_manager_with_empty_project_list._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_directory_entry_loads_nested_projects_without_persisting(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """A directory entry is recursively scanned; each project file is loaded but not persisted."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        top_project = tmp_path / WORKSPACE_PROJECT_FILE
        nested_project = tmp_path / "sub" / WORKSPACE_PROJECT_FILE
        nested_project.parent.mkdir()
        top_project.write_text(self.VALID_PROJECT_YAML)
        nested_project.write_text(self.VALID_PROJECT_YAML)
        yaml_content = self.VALID_PROJECT_YAML

        def get_config_value_side_effect(key: str, default: object = None, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(tmp_path)]
            return default

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        # find_files_recursive takes its max_depth from self.engine.config_manager.discovery_max_depth.
        mock_engine.config_manager.discovery_max_depth = DEFAULT_MAX_SEARCH_DEPTH
        with (
            patch.object(project_manager_with_empty_project_list, "_engine", mock_engine),
            patch.object(project_manager_with_empty_project_list, "_register_project_path") as mock_register,
        ):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=yaml_content,
                    file_size=len(yaml_content),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list._load_registered_projects()

        assert str(top_project) in project_manager_with_empty_project_list._successfully_loaded_project_templates
        assert str(nested_project) in project_manager_with_empty_project_list._successfully_loaded_project_templates
        # Directory-discovered files are covered by the directory entry, so they
        # must not be persisted individually back into config.
        mock_register.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_directory_entry_is_logged_and_skipped(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A directory entry with no project files logs a warning and loads nothing."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(tmp_path)]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        with (
            patch.object(
                project_manager_with_empty_project_list, "_load_and_cache_project_template", new=AsyncMock()
            ) as mock_load,
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            await project_manager_with_empty_project_list._load_registered_projects()
            mock_load.assert_not_called()

        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("contains no" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_load_failure_is_logged_as_warning(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed load is logged as a warning and does not raise."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure

        project_path = str(tmp_path / "missing.yml")
        failure = LoadProjectTemplateResultFailure(
            validation=ProjectValidationInfo(status=ProjectValidationStatus.MISSING),
            result_details="file not found",
        )

        cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = [
            project_path
        ]

        with (
            patch.object(
                project_manager_with_empty_project_list,
                "on_load_project_template_request",
                new=AsyncMock(return_value=failure),
            ),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            await project_manager_with_empty_project_list._load_registered_projects()

        assert project_path not in project_manager_with_empty_project_list._successfully_loaded_project_templates
        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Failed to load registered project" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_app_initialization_complete_loads_registered_projects(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """on_app_initialization_complete loads registered projects after the workspace project."""
        from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        registered_path = tmp_path / "registered.yml"
        yaml_content = self.VALID_PROJECT_YAML

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(registered_path)]
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_project_list._config_manager).workspace_path = tmp_path

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=yaml_content,
                    file_size=len(yaml_content),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list.on_app_initialization_complete(AppInitializationComplete())

        assert str(registered_path) in project_manager_with_empty_project_list._successfully_loaded_project_templates


class TestValidateProjectTemplate:
    """Test ProjectManager.on_validate_project_template_request."""

    @staticmethod
    def _minimal_valid_template() -> dict:
        return {
            "project_template_schema_version": "0.1.0",
            "name": "Test Project",
            "situations": {
                "save_file": {
                    "name": "save_file",
                    "macro": "{file_name_base}.{file_extension}",
                    "policy": {"on_collision": "create_new", "create_dirs": True},
                }
            },
            "directories": {
                "inputs": {"name": "inputs", "path_macro": "inputs"},
            },
        }

    def test_valid_template_returns_good_status(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """A fully valid template validates with GOOD status and no problems."""
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        request = ValidateProjectTemplateRequest(template_data=self._minimal_valid_template())
        result = project_manager_with_empty_project_list.on_validate_project_template_request(request)

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert result.validation.status == ProjectValidationStatus.GOOD
        assert result.validation.problems == []

    def test_partial_policy_marks_template_unusable(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """A situation policy missing on_collision should produce an UNUSABLE result."""
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template = self._minimal_valid_template()
        template["situations"]["save_file"]["policy"] = {"create_dirs": False}

        request = ValidateProjectTemplateRequest(template_data=template)
        result = project_manager_with_empty_project_list.on_validate_project_template_request(request)

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert result.validation.status == ProjectValidationStatus.UNUSABLE
        assert any("situations.save_file.policy" in p.field_path for p in result.validation.problems)

    def test_invalid_directory_macro_marks_template_unusable(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """A directory with an unparsable path_macro should produce a problem."""
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template = self._minimal_valid_template()
        # Unmatched brace is rejected by the macro parser
        template["directories"]["inputs"]["path_macro"] = "inputs/{unclosed"

        request = ValidateProjectTemplateRequest(template_data=template)
        result = project_manager_with_empty_project_list.on_validate_project_template_request(request)

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert result.validation.status == ProjectValidationStatus.UNUSABLE
        assert any(p.field_path == "directories.inputs.path_macro" for p in result.validation.problems)

    def test_missing_name_marks_template_unusable(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """Missing required `name` field returns UNUSABLE with a structured problem."""
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template = self._minimal_valid_template()
        del template["name"]

        request = ValidateProjectTemplateRequest(template_data=template)
        result = project_manager_with_empty_project_list.on_validate_project_template_request(request)

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert result.validation.status == ProjectValidationStatus.UNUSABLE
        assert any(p.field_path == "name" for p in result.validation.problems)

    def test_pydantic_errors_surface_as_structured_problems(
        self, project_manager_with_empty_project_list: ProjectManager
    ) -> None:
        """Pydantic validation errors produce per-field problems, not a stringified exception."""
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template = self._minimal_valid_template()
        # Provide a bogus policy value to trigger a pydantic validator for the enum
        template["situations"]["save_file"]["policy"] = {
            "on_collision": "not_a_real_value",
            "create_dirs": True,
        }

        request = ValidateProjectTemplateRequest(template_data=template)
        result = project_manager_with_empty_project_list.on_validate_project_template_request(request)

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert len(result.validation.problems) >= 1
        problem = result.validation.problems[0]
        assert problem.field_path.startswith("situations.save_file.policy")
        assert problem.message  # non-empty message


class TestLoadProjectTemplatePathCanonicalization:
    """Test that on_load_project_template_request canonicalizes project paths.

    Project IDs and validation-map keys must be keyed off the resolved absolute
    path so the same file loaded via different spellings (relative vs absolute,
    with or without trailing components, etc.) collapses to a single entry.
    """

    VALID_PROJECT_YAML = """\
project_template_schema_version: "0.1.0"
name: Canonicalization Test
situations:
  save_node_output:
    macro: "{outputs}/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
"""

    @pytest.mark.asyncio
    async def test_relative_and_absolute_spellings_share_project_id(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """Loading the same file via a relative and an absolute path produces one entry."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        absolute_path = (tmp_path / "project.yml").resolve()

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=self.VALID_PROJECT_YAML,
                    file_size=len(self.VALID_PROJECT_YAML),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                relative_path = Path("project.yml")
                absolute_result = await project_manager_with_empty_project_list.on_load_project_template_request(
                    LoadProjectTemplateRequest(project_path=absolute_path)
                )
                relative_result = await project_manager_with_empty_project_list.on_load_project_template_request(
                    LoadProjectTemplateRequest(project_path=relative_path)
                )
            finally:
                os.chdir(cwd)

        assert isinstance(absolute_result, LoadProjectTemplateResultSuccess)
        assert isinstance(relative_result, LoadProjectTemplateResultSuccess)
        assert absolute_result.project_id == relative_result.project_id
        assert absolute_result.project_id == str(absolute_path)
        assert (
            list(project_manager_with_empty_project_list._successfully_loaded_project_templates.keys()).count(
                str(absolute_path)
            )
            == 1
        )

    @pytest.mark.asyncio
    async def test_registered_template_status_keyed_by_resolved_path(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """Validation status is stored under the resolved path, not the raw input."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateRequest

        absolute_path = (tmp_path / "missing.yml").resolve()

        cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            await project_manager_with_empty_project_list.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=Path("missing.yml"))
            )
        finally:
            os.chdir(cwd)

        assert absolute_path in project_manager_with_empty_project_list._registered_template_status
        assert Path("missing.yml") not in project_manager_with_empty_project_list._registered_template_status

    @pytest.mark.asyncio
    async def test_tilde_and_absolute_spellings_share_project_id(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Loading the same file via `~/...` and its absolute path produces one entry."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        # Point HOME/USERPROFILE at tmp_path so "~/project.yml" expands to tmp_path / project.yml
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        absolute_path = (tmp_path / "project.yml").resolve()
        tilde_path = Path("~/project.yml")

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=self.VALID_PROJECT_YAML,
                    file_size=len(self.VALID_PROJECT_YAML),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            absolute_result = await project_manager_with_empty_project_list.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=absolute_path)
            )
            tilde_result = await project_manager_with_empty_project_list.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=tilde_path)
            )

        assert isinstance(absolute_result, LoadProjectTemplateResultSuccess)
        assert isinstance(tilde_result, LoadProjectTemplateResultSuccess)
        assert absolute_result.project_id == tilde_result.project_id
        assert absolute_result.project_id == str(absolute_path)
        assert (
            list(project_manager_with_empty_project_list._successfully_loaded_project_templates.keys()).count(
                str(absolute_path)
            )
            == 1
        )


class TestRegisterProjectPathCanonicalization:
    """Test that _register_project_path dedupes across path spellings."""

    def test_already_registered_under_different_spelling_is_not_reappended(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """If the same file is already persisted under a different spelling, skip it."""
        absolute_path = (tmp_path / "project.yml").resolve()

        cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            relative_spelling = str(Path("project.yml").resolve())
            cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = [
                relative_spelling
            ]
            project_manager_with_empty_project_list._register_project_path(str(absolute_path))
        finally:
            os.chdir(cwd)

        cast("Mock", project_manager_with_empty_project_list._config_manager).set_config_value.assert_not_called()

    def test_tilde_spelling_dedupes_against_absolute_entry(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ~-spelled persisted path is matched against an absolute incoming one."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        absolute_path = (tmp_path / "project.yml").resolve()
        cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = [
            "~/project.yml"
        ]

        project_manager_with_empty_project_list._register_project_path(str(absolute_path))

        cast("Mock", project_manager_with_empty_project_list._config_manager).set_config_value.assert_not_called()


class TestLoadRegisteredProjectsCanonicalization:
    """Test that _load_registered_projects treats differently-spelled persisted paths as duplicates."""

    @pytest.mark.asyncio
    async def test_persisted_unresolved_path_matches_loaded_resolved_entry(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """A persisted path is matched against _successfully_loaded_project_templates after resolution."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        resolved_path = (tmp_path / "existing.yml").resolve()
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = project_manager_with_empty_project_list._parse_situation_macros(
            DEFAULT_PROJECT_TEMPLATE.situations, validation
        )
        directory_schemas = project_manager_with_empty_project_list._parse_directory_macros(
            DEFAULT_PROJECT_TEMPLATE.directories, validation
        )
        project_info = ProjectInfo(
            project_id=str(resolved_path),
            project_file_path=resolved_path,
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        project_manager_with_empty_project_list._successfully_loaded_project_templates[str(resolved_path)] = (
            project_info
        )

        cwd = Path.cwd()
        try:
            os.chdir(tmp_path)
            cast("Mock", project_manager_with_empty_project_list._config_manager).get_config_value.return_value = [
                "existing.yml"
            ]
            with patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load:
                await project_manager_with_empty_project_list._load_registered_projects()
        finally:
            os.chdir(cwd)

        mock_load.assert_not_called()


class TestProjectEnvironmentVariableRecursion:
    """Tests for recursive resolution of project template.environment values.

    Env values are parsed as macros and may reference builtins, directory names,
    or other env vars. Values must survive as fully-expanded strings once written
    into os.environ or into the macro resolution bag.
    """

    def _make_pm_with_template(
        self,
        environment: dict[str, str],
        directories: dict[str, str] | None = None,
        *,
        workspace_path: Path = Path("/workspace"),
        project_file_path: Path = Path("/proj/project.yml"),
    ) -> ProjectManager:
        from griptape_nodes.common.project_templates import (
            DirectoryDefinition,
            ProjectTemplate,
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = workspace_path
        mock_config.get_config_value.return_value = "staticfiles"
        mock_secrets = Mock()
        mock_event_manager = Mock()
        pm = ProjectManager(mock_event_manager, mock_config, mock_secrets)

        template = ProjectTemplate(
            project_template_schema_version="0.1.0",
            name="test_project",
            directories={
                name: DirectoryDefinition(name=name, path_macro=path_macro)
                for name, path_macro in (directories or {"outputs": "outputs"}).items()
            },
            situations={},
            environment=environment,
        )

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(template.situations, validation)
        directory_schemas = pm._parse_directory_macros(template.directories, validation)

        project_id = str(project_file_path)
        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_file_path,
            project_base_dir=project_file_path.parent,
            template=template,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._successfully_loaded_project_templates[project_id] = project_info
        pm._current_project_id = project_id
        return pm

    def test_env_value_resolves_literal_string(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"FOO": "hello"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{FOO}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/hello/x.png")

    def test_env_value_references_builtin(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"WORK": "{workspace_dir}/sub"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{WORK}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/sub/x.png")

    def test_env_value_references_directory(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(
            environment={"OUT": "{outputs}/nested"},
            directories={"outputs": "my_outputs"},
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{OUT}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("my_outputs/nested/x.png")

    def test_env_value_references_another_env_var(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"BASE": "root", "FULL": "{BASE}/leaf"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{FULL}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/root/leaf/x.png")

    def test_env_value_chain_multiple_hops(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(
            environment={"A": "{workspace_dir}", "B": "{A}/b", "C": "{B}/c"},
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{C}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/b/c/x.png")

    def test_env_value_cycle_detected(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"A": "{B}", "B": "{A}"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{A}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "cycle" in str(result.result_details).lower()

    def test_env_value_references_unknown_name(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"FOO": "{NOT_DEFINED}"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{FOO}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

    def test_env_value_references_workflow_builtin_without_workflow_fails(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"WF": "{workflow_name}_suffix"})
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False
            mock_engine.context_manager = mock_context

            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{WF}/x.png"), variables={})
            )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

    def test_directory_optional_workflow_dir_degrades_when_no_workflow(self) -> None:
        """A directory path_macro with optional {workflow_dir?:/} degrades to workspace-relative when unsaved."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(
            environment={},
            directories={"inputs": "{workflow_dir?:/}inputs"},
        )
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False
            mock_engine.context_manager = mock_context

            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(parsed_macro=ParsedMacro("{inputs}/img.png"), variables={})
            )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("inputs/img.png")

    def test_directory_required_workflow_dir_still_fails_when_no_workflow(self) -> None:
        """A directory path_macro with required {workflow_dir} still fails when unsaved (regression guard)."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(
            environment={},
            directories={"inputs": "{workflow_dir}/inputs"},
        )
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False
            mock_engine.context_manager = mock_context

            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(parsed_macro=ParsedMacro("{inputs}/img.png"), variables={})
            )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

    def test_directory_optional_workflow_dir_resolves_when_workflow_saved(self) -> None:
        """A directory path_macro with optional {workflow_dir?:/} resolves under the workflow dir once saved."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(
            environment={},
            directories={"inputs": "{workflow_dir?:/}inputs"},
        )
        cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
        # The workflow's file, as its registry entry reports it.
        workflow = _hand_workflow(pm, file_path="/workspace/my_project/my_workflow.json")

        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{inputs}/img.png"), variables={}), workflow
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/my_project/inputs/img.png")

    def test_env_value_optional_workflow_dir_degrades_when_no_workflow(self) -> None:
        """An env value with optional {workflow_dir?:/} degrades gracefully when unsaved."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_template(environment={"WF": "{workflow_dir?:/}sub"})
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_context = Mock()
            mock_context.has_current_workflow.return_value = False
            mock_engine.context_manager = mock_context

            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{WF}/x.png"), variables={})
            )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/sub/x.png")

    def test_apply_project_env_writes_resolved_values_to_os_environ(self) -> None:
        pm = self._make_pm_with_template(environment={"FOO": "{workspace_dir}/sub"})
        assert pm._current_project_id is not None
        project_info = pm._successfully_loaded_project_templates[pm._current_project_id]
        # {workspace_dir} is substituted via str(Path(...)), so the platform's native
        # separator appears in the env value. Compare against the same construction
        # rather than hardcoding forward slashes.
        expected = f"{Path('/workspace')}/sub"
        try:
            original = os.environ.get("FOO")
            pm._apply_project_env(project_info)
            assert os.environ["FOO"] == expected
            pm._restore_project_env()
            if original is None:
                assert "FOO" not in os.environ
            else:
                assert os.environ["FOO"] == original
        finally:
            os.environ.pop("FOO", None)

    def test_macro_falls_back_to_shell_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A bare {VAR} reference should resolve from os.environ when not declared elsewhere."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        monkeypatch.setenv("MY_SHELL_VAR", "from_shell")
        pm = self._make_pm_with_template(environment={})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{MY_SHELL_VAR}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/from_shell/x.png")

    def test_project_env_wins_over_shell_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """If a var exists in both project env and shell env, project env wins."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        monkeypatch.setenv("OVERRIDE_ME", "from_shell")
        pm = self._make_pm_with_template(environment={"OVERRIDE_ME": "from_project"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{OVERRIDE_ME}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("outputs/from_project/x.png")

    def test_env_value_references_shell_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A project env value can recursively reference a shell env var."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        monkeypatch.setenv("SHELL_ROOT", "/my/shell/root")
        pm = self._make_pm_with_template(environment={"PROJECT": "{SHELL_ROOT}/sub"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{PROJECT}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/my/shell/root/sub/x.png")

    def test_unknown_var_still_fails_when_not_in_shell(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A referenced var that exists nowhere (not in project env, not in shell) fails as before."""
        from griptape_nodes.common.macro_parser import ParsedMacro

        monkeypatch.delenv("DEFINITELY_NOT_SET", raising=False)
        pm = self._make_pm_with_template(environment={})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{DEFINITELY_NOT_SET}/x.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MISSING_REQUIRED_VARIABLES

    def test_apply_project_env_skips_on_resolution_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        """If an env value can't be resolved (e.g. cycle), apply is skipped and nothing is written."""
        pm = self._make_pm_with_template(environment={"A": "{B}", "B": "{A}"})
        assert pm._current_project_id is not None
        project_info = pm._successfully_loaded_project_templates[pm._current_project_id]
        os.environ.pop("A", None)
        os.environ.pop("B", None)
        try:
            with caplog.at_level(logging.WARNING):
                pm._apply_project_env(project_info)
            assert "A" not in os.environ
            assert "B" not in os.environ
            assert pm._applied_env_snapshot == {}
        finally:
            os.environ.pop("A", None)
            os.environ.pop("B", None)

    def test_env_values_never_resolve_for_an_open_workflow(self) -> None:
        """Environment values apply to the whole engine, so one using `{workflow_dir}` is skipped, never resolved."""
        pm = self._make_pm_with_template(environment={"ASSETS": "{workflow_dir}/assets", "PLAIN": "{workspace_dir}/x"})
        assert pm._current_project_id is not None
        project_info = pm._successfully_loaded_project_templates[pm._current_project_id]
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.side_effect = lambda: _HANDED_WORKFLOW
        with patch.object(pm, "_engine", mock_engine):
            resolved = pm._resolve_project_env_values(project_info.template, project_info)

        assert resolved == {"PLAIN": f"{Path('/workspace')}/x"}
        mock_engine.only_open_workflow_or_none.assert_not_called()


class TestProjectDirectoryRecursion:
    """Tests for recursive resolution of directory path_macros.

    A directory's path_macro may reference other directories, builtins, env vars,
    or shell env vars. Those references must resolve through the same machinery
    as project env values so nested directory graphs flatten to final paths.
    """

    def _make_pm_with_directories(
        self,
        directories: dict[str, str | PerPlatformPathMacro],
        *,
        environment: dict[str, str] | None = None,
        workspace_path: Path = Path("/workspace"),
        project_file_path: Path = Path("/proj/project.yml"),
    ) -> ProjectManager:
        from griptape_nodes.common.project_templates import (
            DirectoryDefinition,
            ProjectTemplate,
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = workspace_path
        mock_config.get_config_value.return_value = "staticfiles"
        pm = ProjectManager(Mock(), mock_config, Mock())
        _engine_with_nothing_open(pm)

        template = ProjectTemplate(
            project_template_schema_version="0.1.0",
            name="test_project",
            directories={
                name: DirectoryDefinition(name=name, path_macro=path_macro) for name, path_macro in directories.items()
            },
            situations={},
            environment=environment or {},
        )
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(template.situations, validation)
        directory_schemas = pm._parse_directory_macros(template.directories, validation)

        project_id = str(project_file_path)
        pm._successfully_loaded_project_templates[project_id] = ProjectInfo(
            project_id=project_id,
            project_file_path=project_file_path,
            project_base_dir=project_file_path.parent,
            template=template,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._current_project_id = project_id
        return pm

    def test_directory_references_another_directory(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_directories(
            {
                "watch_folder": "{workspace_dir}/watch",
                "watch_output": "{watch_folder}/outputs",
            }
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{watch_output}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/watch/outputs/img.png")

    def test_directory_references_env_var(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_directories(
            directories={"outputs": "{BASE}/outputs"},
            environment={"BASE": "my_base"},
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("my_base/outputs/img.png")

    def test_directory_references_shell_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        monkeypatch.setenv("SHELL_ROOT", "/from/shell")
        pm = self._make_pm_with_directories({"outputs": "{SHELL_ROOT}/outputs"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/from/shell/outputs/img.png")

    def test_directory_cycle_detected(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_directories(
            {
                "a": "{b}/a",
                "b": "{a}/b",
            }
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{a}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR
        from griptape_nodes.retained_mode.events.base_events import ResultDetails

        assert isinstance(result.result_details, ResultDetails)
        assert "cycle" in str(result.result_details).lower()

    def test_directory_references_unknown_name(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_directories({"outputs": "{NOT_DEFINED}/outputs"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

    @pytest.mark.parametrize(
        ("platform_value", "expected_path"),
        [
            ("linux", Path("/mnt/shared/outputs/img.png")),
            ("darwin", Path("/Volumes/Shared/outputs/img.png")),
            ("win32", Path("C:/Shared/outputs/img.png")),
        ],
    )
    def test_directory_per_platform_picks_active_os(
        self, monkeypatch: pytest.MonkeyPatch, platform_value: str, expected_path: Path
    ) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro

        monkeypatch.setattr(sys, "platform", platform_value)
        pm = self._make_pm_with_directories(
            {
                "outputs": PerPlatformPathMacro(
                    linux="/mnt/shared/outputs",
                    darwin="/Volumes/Shared/outputs",
                    windows="C:/Shared/outputs",
                ),
            }
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == expected_path

    @pytest.mark.parametrize("platform_value", ["linux", "darwin", "win32"])
    def test_directory_per_platform_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch, platform_value: str
    ) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro

        monkeypatch.setattr(sys, "platform", platform_value)
        pm = self._make_pm_with_directories({"outputs": PerPlatformPathMacro(default="{workspace_dir}/fallback")})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/fallback/img.png")

    def test_directory_per_platform_active_missing_no_default_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro

        monkeypatch.setattr(sys, "platform", "linux")
        # Mapping has only darwin / windows entries; linux engine and no default => failure.
        pm = self._make_pm_with_directories(
            {
                "outputs": PerPlatformPathMacro(
                    darwin="/Volumes/Shared/outputs",
                    windows="C:/Shared/outputs",
                ),
            }
        )
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert result.failure_reason == PathResolutionFailureReason.MACRO_RESOLUTION_ERROR

    def test_directory_per_platform_empty_mapping_rejected(self) -> None:
        from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro

        with pytest.raises(ValueError, match="at least one"):
            PerPlatformPathMacro()

    def test_directory_per_platform_macro_resolves_recursively(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.common.project_templates.directory import PerPlatformPathMacro

        monkeypatch.setattr(sys, "platform", "darwin")
        # Per-platform value still recurses through {workspace_dir} like the string form.
        pm = self._make_pm_with_directories({"outputs": PerPlatformPathMacro(darwin="{workspace_dir}/mac_outputs")})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/mac_outputs/img.png")

    def test_directory_string_form_still_works(self) -> None:
        # Regression guard: pre-existing string path_macros must keep resolving unchanged.
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._make_pm_with_directories({"outputs": "{workspace_dir}/legacy"})
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/workspace/legacy/img.png")


class TestProjectParentChain:
    """Tests for `parent_project_path` chained inheritance.

    The handler reads YAML via `ReadFileRequest` routed through
    `GriptapeNodes.ahandle_request`. These tests patch that boundary so the
    project files live entirely in memory, keyed by the on-disk paths the
    handler canonicalizes the request paths into.
    """

    BASE_PROJECT_YAML = """\
project_template_schema_version: "0.3.2"
name: Base Project
directories:
  shared_outputs:
    path_macro: "{workspace_dir}/base_outputs"
"""

    CHILD_PROJECT_YAML_TEMPLATE = """\
project_template_schema_version: "0.3.2"
name: Child Project
parent_project_path: "{parent}"
directories:
  child_outputs:
    path_macro: "{{workspace_dir}}/child_outputs"
"""

    GRANDCHILD_PROJECT_YAML_TEMPLATE = """\
project_template_schema_version: "0.3.2"
name: Grandchild Project
parent_project_path: "{parent}"
directories:
  grandchild_outputs:
    path_macro: "{{workspace_dir}}/grandchild_outputs"
"""

    @pytest.fixture
    def pm(self, tmp_path: Path) -> ProjectManager:
        mock_event_manager = Mock()
        mock_config_manager = Mock()
        mock_config_manager.project_config = {}
        mock_config_manager.env_config = {}
        mock_config_manager.merged_config = {}
        _stub_config_for_listing(mock_config_manager, global_workspace=str(tmp_path))
        mock_config_manager.read_config_file_value.return_value = None
        mock_config_manager.workspace_path = tmp_path
        return ProjectManager(mock_event_manager, mock_config_manager, Mock())

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML content based on file path.

        Unknown paths return a failure result so the handler treats them as MISSING.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    @pytest.mark.asyncio
    async def test_binary_content_is_unusable_rather_than_a_crash(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project file read back as bytes fails the load with an explanation.

        The YAML parser would raise on bytes, so _read_overlay checks the content type itself. Worth
        pinning because the read result's `content` is typed loosely enough for this to happen.
        """
        from griptape_nodes.common.project_templates.validation import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        project_path = (tmp_path / "binary.yml").resolve()
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=b"\x00\x01",
                    file_size=2,
                    mime_type="application/octet-stream",
                    encoding=None,
                    result_details="ok",
                )
            )
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert result.validation.status is ProjectValidationStatus.UNUSABLE
        assert "binary content" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_unexpected_read_result_type_is_unusable(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A read that answers with neither success nor a recognized failure is still reported clearly."""
        from griptape_nodes.common.project_templates.validation import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        project_path = (tmp_path / "odd.yml").resolve()
        unexpected = Mock()
        unexpected.failed.return_value = False
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(return_value=unexpected)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert result.validation.status is ProjectValidationStatus.UNUSABLE
        assert "unexpected result type" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_no_parent_still_merges_with_defaults(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project without parent_project_path still merges on top of system defaults."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        child_path = (tmp_path / "child.yml").resolve()
        files = {
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.replace('parent_project_path: "{parent}"\n', "").format(),
        }
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        # Child's own directory survives.
        assert "child_outputs" in result.template.directories
        # System default directories still inherited.
        assert "outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_parent_directories_inherited_into_child(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A child with parent_project_path inherits directories declared by the parent."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        # Inherited from parent.
        assert "shared_outputs" in result.template.directories
        # Declared by child.
        assert "child_outputs" in result.template.directories
        # parent_project_path round-trips on the merged template (so save_overlay can re-emit it).
        # The child YAML stores the parent as a POSIX path (matches what the GUI/engine emit
        # cross-platform), so compare against the POSIX form rather than the platform str().
        assert result.template.parent_project_path == base_path.as_posix()

    @pytest.mark.asyncio
    async def test_multi_level_chain_walks_all_ancestors(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Grandchild inherits from both parent and grandparent in one merged template."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        grandchild_path = (tmp_path / "grandchild.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
            grandchild_path: self.GRANDCHILD_PROJECT_YAML_TEMPLATE.format(parent=child_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=grandchild_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        # All three layers present.
        assert "shared_outputs" in result.template.directories
        assert "child_outputs" in result.template.directories
        assert "grandchild_outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_parent_path_resolves_relative_to_child(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A relative parent_project_path resolves against the child's directory."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        sub_dir = tmp_path / "sub"
        sub_dir.mkdir()
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (sub_dir / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            # Relative path: child sits in tmp_path/sub, so ../base.yml resolves to base_path.
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent="../base.yml"),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert "shared_outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_self_reference_detected_as_cycle(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project that names itself as its own parent fails with a cycle error."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        self_path = (tmp_path / "self.yml").resolve()
        files = {self_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=self_path.as_posix())}

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=self_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert any("Cycle" in p.message and p.field_path == "parent_project_path" for p in result.validation.problems)

    @pytest.mark.asyncio
    async def test_two_node_cycle_detected(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A → B → A is detected and reported."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        a_path = (tmp_path / "a.yml").resolve()
        b_path = (tmp_path / "b.yml").resolve()
        files = {
            a_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=b_path.as_posix()),
            b_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=a_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=a_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert any("Cycle" in p.message for p in result.validation.problems)

    @pytest.mark.asyncio
    async def test_missing_parent_surfaces_as_validation_error(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A child whose parent file is missing fails to load with a clear error."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        missing_parent = (tmp_path / "does_not_exist.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=missing_parent.as_posix())}

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert any(
            "could not be loaded" in p.message and p.field_path == "parent_project_path"
            for p in result.validation.problems
        )

    @pytest.mark.asyncio
    async def test_child_overrides_parent_directory(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Child can override a directory declared by its parent."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()

        # Child overrides shared_outputs that the parent declared.
        child_yaml = f"""\
project_template_schema_version: "0.3.2"
name: Child Override
parent_project_path: "{base_path.as_posix()}"
directories:
  shared_outputs:
    path_macro: "{{workspace_dir}}/child_override"
"""

        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: child_yaml,
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        merged = result.template.directories["shared_outputs"]
        # Override took effect.
        assert merged.path_macro == "{workspace_dir}/child_override"

    @pytest.mark.asyncio
    async def test_list_canonicalizes_relative_parent_project_path(self, pm: ProjectManager, tmp_path: Path) -> None:
        """ListProjectTemplatesRequest must resolve a legacy relative parent_project_path to the parent's id.

        The GUI tree-build relies on string equality between a child's emitted
        parent_project_id and a peer's project_id. A legacy child stores a
        (possibly relative) parent_project_path; the engine must resolve it to the
        parent's registered id before emitting the list, or the tree linkage
        silently falls apart. The parentless base has no explicit id, so its id is
        its canonical path string (the legacy bridge), which is what the child's
        parent_project_id must equal.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        sub_dir = tmp_path / "sub"
        sub_dir.mkdir()
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (sub_dir / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent="../base.yml"),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            base_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=base_path))
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(base_load, LoadProjectTemplateResultSuccess)
        assert isinstance(child_load, LoadProjectTemplateResultSuccess)

        list_result = await pm.on_list_project_templates_request(
            ListProjectTemplatesRequest(include_system_builtins=False)
        )
        by_id = {info.project_id: info for info in list_result.successfully_loaded}

        # Child's parent_project_id from the list must match the base's project_id
        # so the GUI can build the tree via direct string lookup.
        child_info = by_id[str(child_path)]
        assert child_info.parent_project_id == str(base_path)

    @pytest.mark.asyncio
    async def test_parent_project_path_relative_resolves_against_child_yaml(
        self, pm: ProjectManager, tmp_path: Path
    ) -> None:
        """`parent_project_path` written as `./base.yml` resolves against the child YAML's directory.

        Relative encoding is the supported portable form: it doesn't depend on
        runtime workspace state, so the same string resolves to the same
        sibling file regardless of which project is currently active.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent="./base.yml"),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=base_path))
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        # Merged template carries the parent's contribution, so the child sees both directories.
        assert "shared_outputs" in child_load.template.directories
        assert "child_outputs" in child_load.template.directories

    @pytest.mark.asyncio
    async def test_overlay_round_trip_preserves_parent_project_path(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Saving a child's overlay YAML must preserve parent_project_path.

        Covers the GUI save path: load merged template -> edit -> to_overlay_yaml ->
        re-load. If the parent linkage is dropped, edits silently flatten the chain.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)

        # Re-emit the child as overlay YAML against the base parent it was loaded with.
        # The merged result template should still serialize parent_project_path when
        # diffed against a base that doesn't declare one.

        overlay_yaml = result.template.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE)
        # YAML may quote the key; match on the substring, not a strict prefix.
        assert "parent_project_path" in overlay_yaml
        # The path is stored in POSIX form (as written into the child YAML), so compare
        # against the POSIX spelling rather than the platform-native str().
        assert base_path.as_posix() in overlay_yaml

    @pytest.mark.asyncio
    async def test_grandchild_tombstones_grandparent_directory(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A grandchild can null out a directory declared by the grandparent.

        Pins the atomic-overlay merge: tombstones must compose through the chain,
        not just override the immediate parent.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        grandchild_path = (tmp_path / "grandchild.yml").resolve()

        # Grandchild explicitly tombstones `shared_outputs` (declared by grandparent).
        grandchild_yaml = f"""\
project_template_schema_version: "0.3.2"
name: Grandchild
parent_project_path: "{child_path.as_posix()}"
directories:
  shared_outputs: null
  grandchild_outputs:
    path_macro: "{{workspace_dir}}/grandchild_outputs"
"""

        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
            grandchild_path: grandchild_yaml,
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=grandchild_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        # Tombstoned across two levels of inheritance.
        assert "shared_outputs" not in result.template.directories
        # Grandchild's own additions still present.
        assert "grandchild_outputs" in result.template.directories
        # Intermediate child's directory still present.
        assert "child_outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_parent_situations_environment_and_file_ext_dirs_inherit(
        self, pm: ProjectManager, tmp_path: Path
    ) -> None:
        """All inheritable sections (situations, environment, file_extension_directories) flow from parent.

        Existing tests only cover directories; this guards against a "merge handler is
        directories-only" regression in the chain walk.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        rich_parent_yaml = """\
project_template_schema_version: "0.3.2"
name: Rich Parent
situations:
  custom_situation:
    name: custom_situation
    macro: "{outputs}/custom/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
    fallback: null
environment:
  CUSTOM_VAR: "from_parent"
file_extension_directories:
  xyz: "custom_xyz"
"""

        base_path = (tmp_path / "rich_parent.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: rich_parent_yaml,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert "custom_situation" in result.template.situations
        assert result.template.environment.get("CUSTOM_VAR") == "from_parent"
        assert result.template.file_extension_directories.get("xyz") == "custom_xyz"

    @pytest.mark.asyncio
    async def test_two_siblings_with_same_parent_load_independently(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Loading sibling A then sibling B (both pointing at the same parent) must both succeed.

        Guards against the visited-set bleeding across top-level loads.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        sibling_a_path = (tmp_path / "sibling_a.yml").resolve()
        sibling_b_path = (tmp_path / "sibling_b.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            sibling_a_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
            sibling_b_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            a_result = await pm.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=sibling_a_path)
            )
            b_result = await pm.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=sibling_b_path)
            )

        assert isinstance(a_result, LoadProjectTemplateResultSuccess)
        assert isinstance(b_result, LoadProjectTemplateResultSuccess)
        # Both inherit the same parent directory.
        assert "shared_outputs" in a_result.template.directories
        assert "shared_outputs" in b_result.template.directories

    @pytest.mark.asyncio
    async def test_three_node_cycle_detected(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A -> B -> C -> A cycle is reported."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        a_path = (tmp_path / "a.yml").resolve()
        b_path = (tmp_path / "b.yml").resolve()
        c_path = (tmp_path / "c.yml").resolve()
        files = {
            a_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=b_path.as_posix()),
            b_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=c_path.as_posix()),
            c_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=a_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=a_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert any("Cycle" in p.message for p in result.validation.problems)

    @pytest.mark.asyncio
    async def test_cycle_through_relative_paths_detected(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A relative-path cycle (./a <-> ./b) must canonicalize before the visited check fires."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        a_path = (tmp_path / "a.yml").resolve()
        b_path = (tmp_path / "b.yml").resolve()
        files = {
            a_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent="./b.yml"),
            b_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent="./a.yml"),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=a_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert any("Cycle" in p.message for p in result.validation.problems)

    @pytest.mark.asyncio
    async def test_path_linked_parent_registers_without_explicit_load(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A parent reached only via parent_project_path becomes a loaded project itself.

        A child seeded by config (GTN_CONFIG_PROJECT_FILE) is the only project the engine is
        told to load, so its parent never appears in projects_to_register. The chain walk
        reads and merges the parent either way, but without registering it the listing has
        no id to map the link to and emits the parent's path string instead -- which
        GetProjectTemplateRequest then cannot resolve, the symptom this guards.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            GetProjectTemplateRequest,
            GetProjectTemplateResultSuccess,
            ListProjectTemplatesRequest,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            # Only the child is loaded. The parent is never named to the engine.
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        assert str(base_path) in pm._successfully_loaded_project_templates

        list_result = await pm.on_list_project_templates_request(
            ListProjectTemplatesRequest(include_system_builtins=False)
        )
        by_id = {info.project_id: info for info in list_result.successfully_loaded}
        parent_id = by_id[str(child_path)].parent_project_id
        assert parent_id is not None
        assert parent_id == str(base_path)

        # The exact call that failed: the id the listing advertises must be fetchable.
        fetched = pm.on_get_project_template_request(GetProjectTemplateRequest(project_id=parent_id))
        assert isinstance(fetched, GetProjectTemplateResultSuccess)
        assert fetched.template.name == "Base Project"

    @pytest.mark.asyncio
    async def test_ancestor_registration_is_not_persisted(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Inheriting from a parent must not append it to projects_to_register.

        Registration is in-memory identity only. Persisting ancestors would grow the user's
        saved project list every time an unrelated child was opened.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine), patch.object(pm, "_register_project_path") as persist_spy:
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        persisted = [call.args[0] for call in persist_spy.call_args_list]
        assert persisted == [str(child_path)]

    @pytest.mark.asyncio
    async def test_ancestor_registration_preserves_existing_entry(self, pm: ProjectManager, tmp_path: Path) -> None:
        """An already-registered parent keeps its entry when a child later inherits from it.

        The explicit load is the authoritative one (it ran the LOAD_PROJECT checkpoint and
        persisted its path); a child's chain walk must not evict or replace it.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            base_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=base_path))
            entry_after_explicit_load = pm._successfully_loaded_project_templates[str(base_path)]
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(base_load, LoadProjectTemplateResultSuccess)
        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        assert pm._successfully_loaded_project_templates[str(base_path)] is entry_after_explicit_load

    @pytest.mark.asyncio
    async def test_whole_ancestor_chain_registers_from_grandchild_load(
        self, pm: ProjectManager, tmp_path: Path
    ) -> None:
        """Loading a grandchild registers every ancestor, not just its immediate parent."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        grandchild_path = (tmp_path / "grandchild.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
            grandchild_path: self.GRANDCHILD_PROJECT_YAML_TEMPLATE.format(parent=child_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=grandchild_path))

        assert isinstance(load, LoadProjectTemplateResultSuccess)
        registered = pm._successfully_loaded_project_templates
        assert str(base_path) in registered
        assert str(child_path) in registered
        assert str(grandchild_path) in registered

    @pytest.mark.asyncio
    async def test_path_linked_parent_with_explicit_id_is_listed_by_that_id(
        self, pm: ProjectManager, tmp_path: Path
    ) -> None:
        """A path link to a parent carrying an `id` must surface that id, not the path.

        The path string is only a stand-in identity for a project with no `id` of its own.
        When the parent declares one, the path is the wrong answer and no id-keyed lookup
        would ever resolve it.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            GetProjectTemplateRequest,
            GetProjectTemplateResultSuccess,
            ListProjectTemplatesRequest,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_with_id_yaml = """\
project_template_schema_version: "0.3.2"
id: base-project-0001
name: Base With Id
directories:
  shared_outputs:
    path_macro: "{workspace_dir}/base_outputs"
"""
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: base_with_id_yaml,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        assert "base-project-0001" in pm._successfully_loaded_project_templates

        list_result = await pm.on_list_project_templates_request(
            ListProjectTemplatesRequest(include_system_builtins=False)
        )
        by_id = {info.project_id: info for info in list_result.successfully_loaded}
        assert by_id[str(child_path)].parent_project_id == "base-project-0001"

        fetched = pm.on_get_project_template_request(GetProjectTemplateRequest(project_id="base-project-0001"))
        assert isinstance(fetched, GetProjectTemplateResultSuccess)
        assert fetched.template.name == "Base With Id"

    @pytest.mark.asyncio
    async def test_denied_child_leaves_its_parent_unregistered(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A child denied by LOAD_PROJECT must not register the parent its walk read.

        The chain walk runs before the checkpoint, so registering ancestors as they resolve
        would make a one-line child naming a forbidden parent enough to put that parent in
        the registry and expose its template through GetProjectTemplateRequest.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            GetProjectTemplateRequest,
            GetProjectTemplateResultFailure,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            AuthorizationCheckpoint,
            CheckpointDenial,
            CheckpointFailure,
        )

        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            if checkpoint.action == "LoadProject":
                return CheckpointDenial(failures=(CheckpointFailure(detail="Ask your admin to grant this project."),))
            return None

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.side_effect = deny
            mock_engine.ahandle_request = self._file_router(files)
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultFailure)
        assert str(child_path) not in pm._successfully_loaded_project_templates
        assert str(base_path) not in pm._successfully_loaded_project_templates

        fetched = pm.on_get_project_template_request(GetProjectTemplateRequest(project_id=str(base_path)))
        assert isinstance(fetched, GetProjectTemplateResultFailure)

    @pytest.mark.asyncio
    async def test_registered_ancestor_reports_its_own_read_problems(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A registered ancestor carries the problems its own read found, not just merge ones.

        An unresolvable workspace_dir is a recoverable error, so the parent still merges into
        the child. Listing that parent as GOOD with no problems would hide a value the user
        has to fix before the parent can be activated.
        """
        from griptape_nodes.common.project_templates.validation import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        base_with_bad_workspace_yaml = """\
project_template_schema_version: "0.3.2"
name: Base With Bad Workspace
workspace_dir: "{unknown_macro_token}/somewhere"
directories:
  shared_outputs:
    path_macro: "{workspace_dir}/base_outputs"
"""
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {
            base_path: base_with_bad_workspace_yaml,
            child_path: self.CHILD_PROJECT_YAML_TEMPLATE.format(parent=base_path.as_posix()),
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            child_load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(child_load, LoadProjectTemplateResultSuccess)

        list_result = await pm.on_list_project_templates_request(
            ListProjectTemplatesRequest(include_system_builtins=False)
        )
        by_id = {info.project_id: info for info in list_result.successfully_loaded}
        parent_info = by_id[str(base_path)]
        assert parent_info.validation.status == ProjectValidationStatus.FLAWED
        assert any(problem.field_path == "workspace_dir" for problem in parent_info.validation.problems)


class TestSaveProjectTemplate:
    """Tests for `SaveProjectTemplateRequest`'s parent-aware overlay diff.

    The save handler diffs the merged template against either system defaults
    (when there's no parent) or the parent's fully-merged template (when there
    is one). These tests pair a real `tmp_path` write with the `_file_router`
    mock used by `TestProjectParentChain` so the parent can be loaded into the
    registry before the child is saved.
    """

    BASE_PARENT_YAML = """\
project_template_schema_version: "0.3.2"
name: Base Parent
directories:
  outputs:
    path_macro: "outputs2"
"""

    # Description that `outputs` carries via DEFAULT_PROJECT_TEMPLATE -> parent merge.
    # Tests that hand-build a child's `outputs` directory must include this so the
    # child matches the parent's merged value field-for-field; otherwise per-item
    # atomic diff treats the child as divergent on `description`.
    BASE_PARENT_OUTPUTS_DESCRIPTION = "Files generated by nodes during workflow execution."

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML content based on file path.

        Mirrors `TestProjectParentChain._file_router`: unknown paths return a
        FILE_NOT_FOUND failure so the load handler treats them as MISSING.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    @staticmethod
    def _parse_yaml(yaml_text: str) -> dict:
        """Parse a YAML string back into a dict for assertions."""
        from ruamel.yaml import YAML

        yaml_loader = YAML(typ="safe")
        return yaml_loader.load(yaml_text)

    async def _load_parent(self, pm: ProjectManager, parent_path: Path, parent_yaml: str) -> None:
        """Load `parent_yaml` from `parent_path` into the registry."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        files = {parent_path: parent_yaml}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=parent_path))
        assert isinstance(result, LoadProjectTemplateResultSuccess)

    def test_save_refusal_names_the_real_reason_the_parent_could_not_be_resolved(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unset variable in parent_project_path is reported as an unset variable.

        The refusal is correct -- diffing against system defaults would bake the parent's inherited
        values into the child's overlay. What was wrong was the explanation: every unresolvable parent
        was reported as "is relative and no anchor could be resolved", which here is doubly false.
        There is an anchor (the file being saved) and the value is not relative; the variable is
        simply unset, and that is the only sentence an artist can act on.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultFailure,
        )

        monkeypatch.delenv("GTN_TEST_SAVE_MISSING", raising=False)
        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": "${GTN_TEST_SAVE_MISSING}/parent.yml",
            "situations": {},
            "directories": {},
        }

        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )

        assert isinstance(result, SaveProjectTemplateResultFailure)
        details = str(result.result_details)
        assert "GTN_TEST_SAVE_MISSING" in details
        assert "no anchor" not in details
        assert not child_path.exists()

    def test_save_without_parent_diffs_against_system_defaults(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """Regression: with no parent, diff base remains DEFAULT_PROJECT_TEMPLATE."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        child_path = tmp_path / "solo.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "solo",
            "parent_project_path": None,
            "situations": {},
            "directories": {
                "outputs": {"name": "outputs", "path_macro": "custom_outputs"},
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        # Custom value diverges from default ("outputs"), so it must be emitted.
        parsed = self._parse_yaml(child_path.read_text())
        assert parsed["directories"]["outputs"]["path_macro"] == "custom_outputs"

    @pytest.mark.asyncio
    async def test_save_with_parent_omits_inherited_directory(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """Headline bug: child whose merged value matches the parent must omit the directory entirely."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, self.BASE_PARENT_YAML)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",
                    "description": self.BASE_PARENT_OUTPUTS_DESCRIPTION,
                },
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        # Child inherits the value, so neither `directories` nor `outputs` should appear.
        assert "directories" not in parsed or "outputs" not in (parsed.get("directories") or {})

    @pytest.mark.asyncio
    async def test_save_with_parent_emits_diverging_directory(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A child value that differs from the parent must still be emitted."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, self.BASE_PARENT_YAML)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {"name": "outputs", "path_macro": "outputs3"},
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert parsed["directories"]["outputs"]["path_macro"] == "outputs3"

    @pytest.mark.asyncio
    async def test_save_with_parent_emits_new_directory_not_in_parent(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A child directory absent from the parent must appear in the overlay."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, self.BASE_PARENT_YAML)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",
                    "description": self.BASE_PARENT_OUTPUTS_DESCRIPTION,
                },  # inherited
                "scratch": {"name": "scratch", "path_macro": "scratch_dir"},  # new
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert parsed["directories"]["scratch"]["path_macro"] == "scratch_dir"
        # Inherited `outputs` should not be re-emitted.
        assert "outputs" not in parsed["directories"]

    @pytest.mark.asyncio
    async def test_save_with_parent_emits_custom_directory_description(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A child that customizes only `description` (path inherited) must emit the directory."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, self.BASE_PARENT_YAML)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",  # matches parent
                    "description": "Renders ready for delivery.",  # diverges from parent
                },
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        # Per-item atomic diff: when a directory differs at all, the full item is emitted.
        assert parsed["directories"]["outputs"]["description"] == "Renders ready for delivery."
        assert parsed["directories"]["outputs"]["path_macro"] == "outputs2"

    @pytest.mark.asyncio
    async def test_save_with_parent_clears_inherited_directory_description(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A child that clears an inherited directory description must round-trip the null."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        # Parent explicitly sets a description so the child can clear it.
        parent_yaml = """\
project_template_schema_version: "0.3.2"
name: With Description
directories:
  outputs:
    path_macro: "outputs2"
    description: "Parent-level description."
"""
        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, parent_yaml)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",  # matches parent
                    "description": None,  # explicit clear
                },
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        # The description diverges from the parent's, so the directory is emitted with description: null.
        assert parsed["directories"]["outputs"]["description"] is None

        # Round-trip: reload the child and confirm the inherited description is cleared.
        files = {parent_path: parent_yaml, child_path: child_path.read_text()}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            child_load = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=child_path)
            )
        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        assert child_load.template.directories["outputs"].description is None

    @pytest.mark.asyncio
    async def test_save_with_parent_omits_inherited_situation(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A child situation matching the parent's must be omitted."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_yaml = """\
project_template_schema_version: "0.3.2"
name: With Situation
situations:
  save_node_output:
    macro: "{outputs}/{node_name}.{file_extension}"
    policy:
      on_collision: overwrite
      create_dirs: true
    fallback: null
    description: "Custom save"
directories: {}
"""
        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, parent_yaml)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {
                "save_node_output": {
                    "name": "save_node_output",
                    "macro": "{outputs}/{node_name}.{file_extension}",
                    "policy": {"on_collision": "overwrite", "create_dirs": True},
                    "fallback": None,
                    "description": "Custom save",
                },
            },
            "directories": {},
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert "situations" not in parsed or "save_node_output" not in (parsed.get("situations") or {})

    @pytest.mark.asyncio
    async def test_save_with_parent_omits_inherited_environment(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """An environment entry that matches the parent's must be omitted."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_yaml = """\
project_template_schema_version: "0.3.2"
name: With Env
situations: {}
directories: {}
environment:
  FOO: "bar"
"""
        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, parent_yaml)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {},
            "environment": {"FOO": "bar"},
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert "environment" not in parsed or "FOO" not in (parsed.get("environment") or {})

    @pytest.mark.asyncio
    async def test_save_with_parent_emits_tombstone_for_dropped_directory(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """A directory present on the parent but absent from the child must be tombstoned."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_yaml = """\
project_template_schema_version: "0.3.2"
name: With Scratch
directories:
  scratch:
    path_macro: "scratch_dir"
"""
        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, parent_yaml)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {},  # `scratch` deliberately dropped
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert parsed["directories"]["scratch"] is None

    def test_save_with_parent_not_in_registry_fails(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """If the parent isn't loaded, save must fail loudly rather than fall through to defaults."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultFailure,
        )

        unloaded_parent = (tmp_path / "ghost.yml").resolve()
        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": str(unloaded_parent),
            "situations": {},
            "directories": {},
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultFailure)
        details = str(result.result_details)
        assert str(unloaded_parent) in details
        assert "is not loaded" in details
        # File must not have been written.
        assert not child_path.exists()

    @pytest.mark.asyncio
    async def test_save_with_relative_parent_path(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """`parent_project_path` of `./parent.yml` must resolve against the child's directory."""
        from griptape_nodes.retained_mode.events.project_events import (
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        await self._load_parent(project_manager_with_workspace, parent_path, self.BASE_PARENT_YAML)

        child_path = tmp_path / "child.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": "./parent.yml",
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",
                    "description": self.BASE_PARENT_OUTPUTS_DESCRIPTION,
                },  # inherited
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=child_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(child_path.read_text())
        assert "directories" not in parsed or "outputs" not in (parsed.get("directories") or {})

    @pytest.mark.asyncio
    async def test_save_grandchild_diffs_against_parent_merged_chain(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path
    ) -> None:
        """Grandchild's diff base is the parent's *fully-merged* template (which carries grandparent values)."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        grandparent_path = (tmp_path / "grandparent.yml").resolve()
        parent_path = (tmp_path / "parent.yml").resolve()

        grandparent_yaml = self.BASE_PARENT_YAML
        # Parent inherits `outputs: outputs2` silently from grandparent.
        parent_yaml = f"""\
project_template_schema_version: "0.3.2"
name: Middle Parent
parent_project_path: "{grandparent_path.as_posix()}"
"""

        files = {
            grandparent_path: grandparent_yaml,
            parent_path: parent_yaml,
        }
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            gp_load = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=grandparent_path)
            )
            p_load = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=parent_path)
            )
        assert isinstance(gp_load, LoadProjectTemplateResultSuccess)
        assert isinstance(p_load, LoadProjectTemplateResultSuccess)

        grandchild_path = tmp_path / "grandchild.yml"
        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "grandchild",
            "parent_project_path": str(parent_path),
            "situations": {},
            "directories": {
                "outputs": {
                    "name": "outputs",
                    "path_macro": "outputs2",
                    "description": self.BASE_PARENT_OUTPUTS_DESCRIPTION,
                },  # inherited transitively
            },
        }
        result = project_manager_with_workspace.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=grandchild_path, template_data=template_data)
        )
        assert isinstance(result, SaveProjectTemplateResultSuccess)
        parsed = self._parse_yaml(grandchild_path.read_text())
        # Diff base is parent's merged template, which already provides outputs2 from grandparent.
        assert "directories" not in parsed or "outputs" not in (parsed.get("directories") or {})


class TestValidateProjectTemplateParentChain:
    """Tests for ValidateProjectTemplateRequest's parent-chain checks.

    The validator is path-less and consults only the in-memory template registry,
    so these tests seed `_successfully_loaded_project_templates` directly rather
    than driving disk loads.
    """

    @staticmethod
    def _seed_registered_template(pm: ProjectManager, project_id: str, parent_project_path: str | None) -> str:
        r"""Insert a minimal ProjectInfo into the registry for chain-walking purposes.

        Returns the canonical registry key actually used so callers (and the
        edited template's `parent_project_path`) can reference it. The
        manager's chain-walk canonicalizes all parent path lookups, so on
        Windows raw POSIX-style ids like "/a.yml" are normalized to
        "C:\a.yml" before lookup. Mirroring that here keeps the test cross
        -platform.
        """
        from griptape_nodes.common.project_templates import (
            ProjectTemplate,
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        canonical_id = str(canonicalize_for_identity(Path(project_id)))
        canonical_parent: str | None = None
        if parent_project_path is not None:
            canonical_parent = str(canonicalize_for_identity(Path(parent_project_path)))
        template = ProjectTemplate(
            project_template_schema_version="0.3.2",
            name=canonical_id,
            parent_project_path=canonical_parent,
            situations={},
            directories={},
        )
        pm._successfully_loaded_project_templates[canonical_id] = ProjectInfo(
            project_id=canonical_id,
            project_file_path=Path(canonical_id),
            project_base_dir=Path(canonical_id).parent,
            template=template,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )
        return canonical_id

    def test_no_parent_passes(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """A template with parent_project_path == None is valid."""
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": None,
            "situations": {},
            "directories": {},
        }
        result = project_manager_with_empty_project_list.on_validate_project_template_request(
            ValidateProjectTemplateRequest(template_data=template_data)
        )
        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert not any(p.field_path == "parent_project_path" for p in result.validation.problems)

    def test_parent_not_registered_passes(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """A parent_project_path that isn't in the registry yet is silently allowed.

        Load will catch a truly missing parent. We don't want validate to fail
        on first-time edits where the user just hasn't registered the parent.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "child",
            "parent_project_path": "/some/unregistered/parent.yml",
            "situations": {},
            "directories": {},
        }
        result = project_manager_with_empty_project_list.on_validate_project_template_request(
            ValidateProjectTemplateRequest(template_data=template_data)
        )
        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert not any(p.field_path == "parent_project_path" for p in result.validation.problems)

    def test_deep_chain_in_registry_passes(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """A -> B -> C with no cycle is valid even when all three are registered."""
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        c_id = self._seed_registered_template(
            project_manager_with_empty_project_list, "/c.yml", parent_project_path=None
        )
        b_id = self._seed_registered_template(
            project_manager_with_empty_project_list, "/b.yml", parent_project_path=c_id
        )

        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "a",
            "parent_project_path": b_id,
            "situations": {},
            "directories": {},
        }
        result = project_manager_with_empty_project_list.on_validate_project_template_request(
            ValidateProjectTemplateRequest(template_data=template_data)
        )
        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert not any(p.field_path == "parent_project_path" for p in result.validation.problems)

    def test_cycle_in_registry_detected(self, project_manager_with_empty_project_list: ProjectManager) -> None:
        """If the user picks parent B whose chain points back to A, validate fails."""
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        # Registry already has B -> A. User now edits A and picks B as parent.
        a_id = self._seed_registered_template(
            project_manager_with_empty_project_list, "/a.yml", parent_project_path=None
        )
        b_id = self._seed_registered_template(
            project_manager_with_empty_project_list, "/b.yml", parent_project_path=a_id
        )

        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "a edited",
            "parent_project_path": b_id,
            "situations": {},
            "directories": {},
        }
        # Pass project_id so validator seeds visited set with self.
        result = project_manager_with_empty_project_list.on_validate_project_template_request(
            ValidateProjectTemplateRequest(template_data=template_data, project_id=a_id)
        )
        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        assert any(p.field_path == "parent_project_path" and "Cycle" in p.message for p in result.validation.problems)

    def test_relative_parent_with_no_anchor_says_so_instead_of_going_quiet(
        self, project_manager_with_empty_project_list: ProjectManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A brand-new template's relative parent_project_path cannot be placed, and that is logged.

        Validation is path-less: an unregistered template has no file of its own, so there is no
        directory to resolve `../base.yml` against. The chain walk correctly stops (load-time
        detection still applies), but it used to stop with no record at all -- the one route that can
        reach this case skipped the reason and returned, while every sibling failure logged one. A
        chain that silently ends looks identical to a project with no parent.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ValidateProjectTemplateRequest,
            ValidateProjectTemplateResultSuccess,
        )

        template_data = {
            "project_template_schema_version": "0.3.2",
            "name": "brand new child",
            "parent_project_path": "../base.yml",
            "situations": {},
            "directories": {},
        }

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = project_manager_with_empty_project_list.on_validate_project_template_request(
                ValidateProjectTemplateRequest(template_data=template_data)
            )

        assert isinstance(result, ValidateProjectTemplateResultSuccess)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        matching = [m for m in warnings if "../base.yml" in m]
        assert len(matching) == 1, warnings
        assert "relative path" in matching[0]
        # The reason must be the anchor, not a variable: there is no variable in this value at all.
        assert "no value is set" not in matching[0]


class TestPerPlatformProjectsToRegister:
    """`projects_to_register` accepts per-platform mappings; behavior matches plain strings on the active platform."""

    VALID_PROJECT_YAML = """\
project_template_schema_version: "0.1.0"
name: Per-Platform Project
situations:
  save_node_output:
    macro: "{outputs}/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
"""

    @pytest.mark.asyncio
    async def test_per_platform_entry_loads_active_platform_path(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A per-platform mapping resolves to the active OS's path and is loaded."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        monkeypatch.setattr("sys.platform", "darwin")
        active_path = tmp_path / "darwin_project.yml"
        other_path = tmp_path / "linux_project.yml"
        entry = {
            "darwin": str(active_path),
            "linux": str(other_path),
            "windows": "Z:\\unused.yml",
        }

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [entry]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=self.VALID_PROJECT_YAML,
                    file_size=len(self.VALID_PROJECT_YAML),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list._load_registered_projects()

        assert str(active_path) in project_manager_with_empty_project_list._successfully_loaded_project_templates
        assert str(other_path) not in project_manager_with_empty_project_list._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_per_platform_entry_falls_back_to_default(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When no platform key matches, `default` is used."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        monkeypatch.setattr("sys.platform", "linux")
        default_path = tmp_path / "default_project.yml"
        entry = {
            "darwin": "/Volumes/unused.yml",
            "default": str(default_path),
        }

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [entry]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=self.VALID_PROJECT_YAML,
                    file_size=len(self.VALID_PROJECT_YAML),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list._load_registered_projects()

        assert str(default_path) in project_manager_with_empty_project_list._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_per_platform_entry_no_match_no_default_skips_with_warning(
        self,
        project_manager_with_empty_project_list: ProjectManager,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A per-platform entry with no key for the active OS and no `default` is skipped + logged."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        # Patch the per-platform selector directly rather than `sys.platform`. The skip
        # path emits a `logger.warning(...)`, which on first call lazily constructs the
        # GriptapeNodes singleton; that init reads the *real* `sys.platform` to set up
        # OS-specific resources, and falls into `os.uname()` on Linux/Mac branches.
        # On a Windows CI host with `sys.platform` faked to "linux", that crashes.
        monkeypatch.setattr(
            "griptape_nodes.common.project_templates.directory.active_platform_key",
            lambda: "linux",
        )
        entry = {
            "darwin": "/Volumes/unused.yml",
            "windows": "Z:\\unused.yml",
        }

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [entry]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        with (
            patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load,
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            await project_manager_with_empty_project_list._load_registered_projects()
            mock_load.assert_not_called()

        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("no key for the active platform" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_invalid_per_platform_entry_skipped_with_warning(
        self, project_manager_with_empty_project_list: ProjectManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A dict with unknown keys (e.g., `osx`) fails validation and is skipped + logged."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        entry = {"osx": "/Volumes/unused.yml"}

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [entry]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        with (
            patch.object(
                project_manager_with_empty_project_list, "on_load_project_template_request", new=AsyncMock()
            ) as mock_load,
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            await project_manager_with_empty_project_list._load_registered_projects()
            mock_load.assert_not_called()

        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("invalid per-platform projects_to_register entry" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    async def test_plain_string_entry_still_loads(
        self, project_manager_with_empty_project_list: ProjectManager, tmp_path: Path
    ) -> None:
        """Regression: plain-string entries continue to load (no per-platform handling needed)."""
        from griptape_nodes.retained_mode.events.os_events import ReadFileResultSuccess
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        project_path = tmp_path / "string_project.yml"

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(project_path)]
            return []

        cast(
            "Mock", project_manager_with_empty_project_list._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_empty_project_list, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_empty_project_list._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = AsyncMock(
                return_value=ReadFileResultSuccess(
                    content=self.VALID_PROJECT_YAML,
                    file_size=len(self.VALID_PROJECT_YAML),
                    mime_type="text/plain",
                    encoding="utf-8",
                    result_details="ok",
                )
            )

            await project_manager_with_empty_project_list._load_registered_projects()

        assert str(project_path) in project_manager_with_empty_project_list._successfully_loaded_project_templates


class TestPerPlatformParentProjectPath:
    """`parent_project_path` accepts per-platform mappings; selection happens at every read site."""

    BASE_PROJECT_YAML = """\
project_template_schema_version: "0.3.3"
name: Base Parent
directories:
  shared_outputs:
    path_macro: "{workspace_dir}/base_outputs"
"""

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML content based on file path."""
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    @pytest.mark.asyncio
    async def test_load_child_with_per_platform_parent_resolves_active_platform(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A child storing parent_project_path as a per-platform mapping resolves correctly at load time."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        monkeypatch.setattr("sys.platform", "darwin")
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        child_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Child\n"
            "parent_project_path:\n"
            f'  darwin: "{base_path.as_posix()}"\n'
            '  linux: "/mnt/unused.yml"\n'
            "directories:\n"
            "  child_outputs:\n"
            '    path_macro: "{workspace_dir}/child_outputs"\n'
        )
        files = {
            base_path: self.BASE_PROJECT_YAML,
            child_path: child_yaml,
        }

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=child_path)
            )

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert "shared_outputs" in result.template.directories
        assert "child_outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_load_child_with_per_platform_parent_no_match_is_an_error(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No platform key matching and no `default` is a load error, not a silent reparent.

        Loading such a child against the system defaults would drop everything the parent was
        supposed to supply -- its directories, situations and libraries root -- while still reporting
        success, so the artist would see a project that opens and behaves like a different project.
        The `default` key exists to say what other platforms should use; omitting it expresses no
        intent to honor.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        monkeypatch.setattr("sys.platform", "linux")
        child_path = (tmp_path / "child.yml").resolve()
        child_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Child\n"
            "parent_project_path:\n"
            '  darwin: "/Volumes/unused.yml"\n'
            '  windows: "Z:\\\\unused.yml"\n'
            "directories:\n"
            "  child_outputs:\n"
            '    path_macro: "{workspace_dir}/child_outputs"\n'
        )
        files = {child_path: child_yaml}

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=child_path)
            )

        assert isinstance(result, LoadProjectTemplateResultFailure)
        assert result.validation.status is ProjectValidationStatus.UNUSABLE
        problems = [p for p in result.validation.problems if p.field_path == "parent_project_path"]
        assert len(problems) == 1
        assert "no path for this platform" in problems[0].message
        # A nested block anchors at its first child key (`darwin:`), which is where the line tracker
        # points -- close enough for an editor to jump to the offending field.
        assert problems[0].line_number == _line_of(child_yaml, "darwin:")

    @pytest.mark.asyncio
    async def test_load_child_with_per_platform_parent_falls_back_to_default(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `default` key on the per-platform parent is consulted when the active OS key is missing."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        monkeypatch.setattr("sys.platform", "linux")
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        child_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Child\n"
            "parent_project_path:\n"
            '  darwin: "/Volumes/unused.yml"\n'
            f'  default: "{base_path.as_posix()}"\n'
            "directories: {}\n"
        )
        files = {base_path: self.BASE_PROJECT_YAML, child_path: child_yaml}

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=child_path)
            )

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert "shared_outputs" in result.template.directories

    @pytest.mark.asyncio
    async def test_per_platform_parent_round_trips_through_in_memory_template(
        self, project_manager_with_workspace: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The merged template preserves the per-platform mapping (not flattened to active-platform string)."""
        from griptape_nodes.common.project_templates import PerPlatformProjectPath
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        monkeypatch.setattr("sys.platform", "darwin")
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        child_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Child\n"
            "parent_project_path:\n"
            f'  darwin: "{base_path.as_posix()}"\n'
            '  linux: "/mnt/base.yml"\n'
            "directories: {}\n"
        )
        files = {base_path: self.BASE_PROJECT_YAML, child_path: child_yaml}

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(project_manager_with_workspace, "_engine", mock_engine):
            cast(
                "Mock", project_manager_with_workspace._event_manager
            ).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await project_manager_with_workspace.on_load_project_template_request(
                LoadProjectTemplateRequest(project_path=child_path)
            )

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        # The in-memory `parent_project_path` is the union object, not a single string.
        assert isinstance(result.template.parent_project_path, PerPlatformProjectPath)
        assert result.template.parent_project_path.darwin == base_path.as_posix()
        assert result.template.parent_project_path.linux == "/mnt/base.yml"


class TestProjectPathFieldValidation:
    """A declared path field that cannot produce a path is recorded, naming field, line and cause.

    The rule, uniform across `workspace_dir`, `libraries_dir` and `parent_project_path`: ABSENT means
    "fall through to the next source", PRESENT-but-unresolvable means the project is broken. The only
    alternative is to discard what the user wrote and put their workspace or their libraries somewhere
    they never named, which is how a shared project ends up silently installing a second copy of every
    library on a teammate's machine.

    What "broken" costs differs by field. A broken `parent_project_path` fails the load (UNUSABLE):
    the template cannot be merged without its base. A broken `workspace_dir`/`libraries_dir` loads
    FLAWED with an ERROR problem: the project stays loadable and editable -- so the user can fix the
    bad value in the app instead of hand-editing YAML and restarting -- while activation refuses it
    (the gate at the top of _activate_project).

    These tests drive the REAL `_read_overlay` through `on_load_project_template_request` with YAML on
    disk, because `_read_overlay` is where the check lives -- the `_build_pm` harness used by the
    resolver tests stubs exactly that method out.
    """

    @pytest.fixture
    def pm(self, tmp_path: Path) -> ProjectManager:
        mock_event_manager = Mock()
        mock_config_manager = Mock()
        mock_config_manager.project_config = {}
        mock_config_manager.env_config = {}
        mock_config_manager.merged_config = {}
        mock_config_manager.read_config_file_value.return_value = None
        mock_config_manager.workspace_path = tmp_path
        _stub_config_for_listing(mock_config_manager, global_workspace=str(tmp_path / "global-ws"))
        return ProjectManager(mock_event_manager, mock_config_manager, Mock())

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML content based on file path."""
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    async def _load(self, pm: ProjectManager, files: dict[Path, str], project_path: Path) -> Any:
        """Load one project through the real handler, with the other files readable as ancestors."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateRequest

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            return await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

    @pytest.mark.asyncio
    async def test_unset_variable_in_libraries_dir_loads_flawed(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`${GTN_TEST_LIBS}/libraries` with the variable unset is a recorded error, not a fallback.

        An unresolvable declaration is never quietly replaced with `<workspace>/libraries` --
        activation refuses the project. But the project still LOADS (FLAWED, with the field, cause
        and line on the validation) so the bad value can be seen and fixed in the app instead of
        hand-editing YAML and restarting the engine.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.common.project_templates.validation import ProjectValidationProblemSeverity
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.delenv("GTN_TEST_LIBS", raising=False)
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.FLAWED
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert problems[0].severity is ProjectValidationProblemSeverity.ERROR
        assert "no value is set for GTN_TEST_LIBS" in problems[0].message
        assert problems[0].line_number == _line_of(project_yaml, "libraries_dir:")

    @pytest.mark.asyncio
    async def test_macro_token_in_workspace_dir_loads_flawed(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A `{macro}` token in a path field is refused rather than becoming a folder of that name.

        Macros resolve against runtime state that does not exist yet when these fields are read, so
        `{outputs}` here can only ever mean a directory literally called `{outputs}`. The project
        still loads (FLAWED) so the field can be corrected in the app; activation refuses it.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\nname: Studio Project\nworkspace_dir: "{outputs}/work"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.FLAWED
        problems = [p for p in result.validation.problems if p.field_path == "workspace_dir"]
        assert len(problems) == 1
        assert "macro tokens are not supported" in problems[0].message
        assert "outputs" in problems[0].message
        assert problems[0].line_number == _line_of(project_yaml, "workspace_dir:")

    @pytest.mark.asyncio
    async def test_percent_reference_in_libraries_dir_loads_flawed(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `%NAME%` reference that expands to nothing is a recorded error on every platform.

        `%NAME%` expands only on Windows, so elsewhere it never resolves at all. Either way the value
        has no answer, and a real directory whose name happens to contain `%SHOT_CODE%` is now refused
        rather than used literally -- the deliberate cost of treating the form as a variable.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.delenv("SHOT_CODE", raising=False)
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\nname: Studio Project\nlibraries_dir: "%SHOT_CODE%/libs"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.FLAWED
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert "no value is set for SHOT_CODE" in problems[0].message

    @pytest.mark.asyncio
    async def test_platform_gap_in_libraries_dir_loads_flawed(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A per-platform mapping with no entry for this OS and no `default` is a recorded error.

        `default` exists precisely to say what the platforms you did not name should get. A mapping
        that names only Windows says nothing about a Linux teammate, so there is nothing to honor and
        nothing to guess -- the project loads FLAWED and activation refuses it.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setattr("sys.platform", "linux")
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            "libraries_dir:\n"
            '  darwin: "/Volumes/fast/libs"\n'
            '  windows: "D:/libs"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.FLAWED
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert "no path for this platform (linux) and no 'default'" in problems[0].message
        # A nested block anchors at its first child key (`darwin:`), which is close enough for an
        # editor to jump to the offending field.
        assert problems[0].line_number == _line_of(project_yaml, "darwin:")

    @pytest.mark.asyncio
    async def test_quoted_variable_value_loads_flawed_instead_of_anchoring_under_the_project(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A variable whose value carries quotes is refused, not quietly relocated.

        Quotes wrapping a whole value are cleaned, but a variable supplying only a PREFIX moves its
        own quotes into the interior, where there is nothing left to strip. The leading quote then
        makes an absolute path look relative, so it would be anchored under the project directory --
        libraries installing somewhere the project never named, reported as a clean resolve.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setenv("GTN_TEST_QUOTED_ROOT", '"/mnt/studio"')
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_QUOTED_ROOT}/libs"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.FLAWED
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert "expanded to a quoted value" in problems[0].message
        # The actionable half: the quotes are in the variable, so telling the user to edit this field
        # would send them to the wrong file.
        assert "remove the quotes from the variable's value" in problems[0].message
        assert problems[0].line_number == _line_of(project_yaml, "libraries_dir:")

    @pytest.mark.asyncio
    async def test_quoted_variable_supplying_the_whole_value_still_resolves(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The shape sanitizing was written for keeps working: quotes around the entire value.

        Guards the boundary of the refusal above. A shell-exported `ROOT='"/mnt/studio"'` used on its
        own is unambiguous -- the quotes surround everything, so they can be stripped -- and turning
        that into a failed load would break the case `sanitize_path_string` exists to absorb.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setenv("GTN_TEST_QUOTED_WHOLE", f'"{tmp_path.as_posix()}/studio-libs"')
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_QUOTED_WHOLE}"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)

    @pytest.mark.asyncio
    async def test_platform_gap_message_names_the_yaml_key_not_sys_platform(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The message names the key the user must add (`windows`), not `sys.platform` (`win32`).

        The two strings are the same on Linux and macOS, so every other platform-gap test passes
        either way. Windows is the one platform where they differ, and telling someone their mapping
        has "no path for this platform (win32)" points them at a key that does not exist in the
        schema.

        Patches the selector rather than `sys.platform` so the assertion holds on any host: a real
        `sys.platform` of `win32` OR `linux` must be absent from the message, and neither is the
        value being reported.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setattr(
            "griptape_nodes.common.project_templates.directory.active_platform_key",
            lambda: "windows",
        )
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            "libraries_dir:\n"
            '  darwin: "/Volumes/fast/libs"\n'
            '  linux: "/mnt/fast/libs"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert "no path for this platform (windows) and no 'default'" in problems[0].message
        assert sys.platform not in problems[0].message

    @pytest.mark.asyncio
    async def test_platform_with_no_key_is_told_default_is_the_only_remedy(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On a platform the schema cannot name, the message must not suggest naming it.

        `PerPlatformProjectPath` sets `extra="forbid"`, so on FreeBSD there is no key to add -- a
        message reading "no path for this platform (freebsd13) ... or an entry for this one" describes
        a fix that fails validation, which is the same confidently-wrong-cause failure this whole
        field-resolution path exists to avoid. `default` is the only way out, and the message says so.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setattr(
            "griptape_nodes.common.project_templates.directory.active_platform_key",
            lambda: "",
        )
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            "libraries_dir:\n"
            '  darwin: "/Volumes/fast/libs"\n'
            '  linux: "/mnt/fast/libs"\n'
            '  windows: "Z:\\\\fast\\\\libs"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        problems = [p for p in result.validation.problems if p.field_path == "libraries_dir"]
        assert len(problems) == 1
        assert f"no path for this platform (unsupported ({sys.platform})) and no 'default'" in problems[0].message
        assert "or an entry for this one" not in problems[0].message
        assert "'default' is the only way to name it" in problems[0].message

    @pytest.mark.asyncio
    async def test_every_broken_field_is_reported_in_one_load(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All three fields are checked, so the user fixes everything in one pass, not one per restart."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultFailure

        monkeypatch.delenv("GTN_TEST_WS", raising=False)
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'workspace_dir: "${GTN_TEST_WS}/work"\n'
            'libraries_dir: "{outputs}/libs"\n'
            'parent_project_path: "{project_dir}/base.yml"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultFailure)
        broken_fields = {p.field_path for p in result.validation.problems}
        assert broken_fields == {"workspace_dir", "libraries_dir", "parent_project_path"}
        for field_name in broken_fields:
            assert field_name in str(result.result_details)

    @pytest.mark.asyncio
    async def test_absent_path_fields_load_normally(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Declaring none of the three fields is not an error -- absence still means "next source"."""
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = 'project_template_schema_version: "0.3.3"\nname: Studio Project\ndirectories: {}\n'

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)

    @pytest.mark.asyncio
    async def test_resolvable_variable_loads_and_keeps_the_raw_value(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A variable that IS set loads, and the template keeps the unexpanded value verbatim.

        Validation must not rewrite the field: the raw form is what makes the project portable to the
        next machine, where the variable points somewhere else.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.setenv("GTN_TEST_LIBS", str(tmp_path / "studio"))
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )

        result = await self._load(pm, {project_path: project_yaml}, project_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.template.libraries_dir == "${GTN_TEST_LIBS}/libraries"

    @pytest.mark.asyncio
    async def test_child_of_project_with_unresolvable_libraries_dir_loads_but_cannot_inherit(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A FLAWED parent no longer bricks its descendants, but they cannot activate around it.

        The child loads (its own fields are fine, and the parent's overlay is readable), so the
        family stays visible and fixable in the app. What is preserved from the old fail-closed
        behavior is the guarantee that mattered: the libraries decision comes back BLOCKED rather
        than falling back to the workspace default, so no descendant quietly installs libraries
        somewhere the base never named.
        """
        from griptape_nodes.retained_mode.events.project_events import LoadProjectTemplateResultSuccess

        monkeypatch.delenv("GTN_TEST_LIBS", raising=False)
        base_path = (tmp_path / "base.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        base_yaml = (
            'project_template_schema_version: "0.3.3"\nname: Base\nlibraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )
        child_yaml = (
            f'project_template_schema_version: "0.3.3"\nname: Child\nparent_project_path: "{base_path.as_posix()}"\n'
        )
        # The offline walk locates an unregistered legacy parent by checking the real filesystem
        # (_resolve_parent_id_to_path), so the files must exist on disk as well as in the router.
        base_path.write_text(base_yaml, encoding="utf-8")
        child_path.write_text(child_yaml, encoding="utf-8")
        files = {base_path: base_yaml, child_path: child_yaml}

        result = await self._load(pm, files, child_path)

        assert isinstance(result, LoadProjectTemplateResultSuccess)

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            mock_engine.ahandle_request = self._file_router(files)
            libraries_decision = await pm._decide_libraries_root_from_disk(child_path, None, {})

        assert libraries_decision.libraries_root is None
        assert libraries_decision.blocked_reason is not None
        assert "cannot be resolved" in libraries_decision.blocked_reason
        assert "no value is set for GTN_TEST_LIBS" in libraries_decision.blocked_reason

    @pytest.mark.asyncio
    async def test_flawed_project_is_listed_as_loaded_with_no_libraries_root(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A FLAWED project surfaces in successfully_loaded, with no answer for the broken path.

        The GUI needs both halves: the project appears in the list (so it can be opened and the bad
        value fixed in the app), and its libraries_root is None rather than a fallback path it will
        never use -- the validation problems on the entry say why. The workspace, which the project
        does not declare, still resolves normally.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )

        monkeypatch.delenv("GTN_TEST_LIBS", raising=False)
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\nname: Broken\nlibraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )
        files = {project_path: project_yaml}
        await self._load(pm, files, project_path)

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            mock_engine.ahandle_request = self._file_router(files)
            listing = await pm.on_list_project_templates_request(
                ListProjectTemplatesRequest(include_system_builtins=False)
            )

        assert isinstance(listing, ListProjectTemplatesResultSuccess)
        assert listing.failed_to_load == []
        assert len(listing.successfully_loaded) == 1
        entry = listing.successfully_loaded[0]
        assert entry.workspace_dir is not None
        assert entry.libraries_root is None
        assert any(p.field_path == "libraries_dir" for p in entry.validation.problems)

    @pytest.mark.asyncio
    async def test_activation_gate_refuses_a_flawed_project(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A loadable FLAWED project is refused at activation, naming the field and cause.

        Loading FLAWED is what keeps the project editable; this is the other half of the contract --
        the broken declaration is never silently replaced with a fallback location at activation.
        Drives _activate_project (not the gate helper) because the ORDERING is part of the
        contract: the refusal must land before _current_project_id moves or any config layer is
        touched. Otherwise a boot-time refusal (where the caller's rollback used not to run)
        strands the engine on the refused project with its layers cleared but never reloaded, and
        on_app_initialization_complete skips the system-defaults fallback.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateResultSuccess,
            SetCurrentProjectResultFailure,
        )

        monkeypatch.delenv("GTN_TEST_LIBS", raising=False)
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )
        result = await self._load(pm, {project_path: project_yaml}, project_path)
        assert isinstance(result, LoadProjectTemplateResultSuccess)

        config = cast("Mock", pm._config_manager)
        config.clear_project_layers.reset_mock()
        config.load_project_config.reset_mock()
        current_before = pm._current_project_id

        outcome = await pm._activate_project(result.project_id)

        assert isinstance(outcome.failure, SetCurrentProjectResultFailure)
        assert "declared paths cannot be resolved" in str(outcome.failure.result_details)
        assert "no value is set for GTN_TEST_LIBS" in str(outcome.failure.result_details)
        # The refusal is a no-op: nothing became current and no config layer was touched.
        assert pm._current_project_id == current_before
        config.clear_project_layers.assert_not_called()
        config.load_project_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_activation_gate_re_resolves_after_the_environment_breaks(
        self, pm: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate re-resolves at activation time instead of trusting the load-time verdict.

        A project can load GOOD and then have its variable deleted (or the reverse); the environment
        the declaration resolves against is live state. Activating on the stale verdict would apply
        a workspace/libraries layer built from a value that no longer exists.
        """
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateResultSuccess,
            SetCurrentProjectResultFailure,
        )

        monkeypatch.setenv("GTN_TEST_LIBS", str(tmp_path / "studio"))
        project_path = (tmp_path / "griptape-nodes-project.yml").resolve()
        project_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Studio Project\n"
            'libraries_dir: "${GTN_TEST_LIBS}/libraries"\n'
        )
        result = await self._load(pm, {project_path: project_yaml}, project_path)
        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.validation.status is ProjectValidationStatus.GOOD

        monkeypatch.delenv("GTN_TEST_LIBS")
        outcome = await pm._activate_project(result.project_id)

        assert isinstance(outcome.failure, SetCurrentProjectResultFailure)
        assert "no value is set for GTN_TEST_LIBS" in str(outcome.failure.result_details)


class TestListProjectTemplatesEffectivePaths:
    """The listing reports where each project's files and libraries actually land.

    This is what #5204 asked for: `libraries_dir` is decoupled from the workspace and inherits down
    the parent chain, so the GUI cannot derive the location from anything it already holds.

    Both paths are resolved from DISK, the way activation resolves them for any project declaring a
    parent -- never through the live merged config, whose layers belong to whichever project happens
    to be open. `test_answers_do_not_depend_on_which_project_is_open` is the guard on that.
    """

    @pytest.fixture
    def global_workspace(self, tmp_path: Path) -> Path:
        return (tmp_path / "global-ws").resolve()

    @pytest.fixture
    def mock_config(self, global_workspace: Path) -> Mock:
        mock_config_manager = Mock()
        mock_config_manager.project_config = {}
        mock_config_manager.env_config = {}
        mock_config_manager.merged_config = {}
        mock_config_manager.read_config_file_value.return_value = None
        mock_config_manager.workspace_path = global_workspace
        _stub_config_for_listing(mock_config_manager, global_workspace=str(global_workspace))
        return mock_config_manager

    @pytest.fixture
    def pm(self, mock_config: Mock) -> ProjectManager:
        return ProjectManager(Mock(), mock_config, Mock())

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML content based on file path."""
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    async def _load_then_list(
        self, pm: ProjectManager, files: dict[Path, str], load_order: list[Path]
    ) -> dict[str, Any]:
        """Load each project through the real handler, then list, keyed by project file path.

        Both halves run against one router so the listing's own disk walks read the same YAML the
        loads did.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            for project_path in load_order:
                load_result = await pm.on_load_project_template_request(
                    LoadProjectTemplateRequest(project_path=project_path)
                )
                assert isinstance(load_result, LoadProjectTemplateResultSuccess), load_result.result_details
            listing = await pm.on_list_project_templates_request(
                ListProjectTemplatesRequest(include_system_builtins=False)
            )

        assert isinstance(listing, ListProjectTemplatesResultSuccess)
        # Builtins are excluded from the request, so every entry here is file-backed; the None guard is
        # only to key the dict by a real path.
        return {
            info.project_file_path: info for info in listing.successfully_loaded if info.project_file_path is not None
        }

    @pytest.mark.asyncio
    async def test_declared_libraries_dir_is_reported_absolute(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project's own relative `libraries_dir` is reported as an absolute path under its own dir."""
        project_path = (tmp_path / "solo" / "griptape-nodes-project.yml").resolve()
        files = {
            project_path: (
                'project_template_schema_version: "0.3.3"\nname: Solo\nlibraries_dir: "./shared-libraries"\n'
            )
        }

        by_path = await self._load_then_list(pm, files, [project_path])

        info = by_path[str(project_path)]
        assert info.libraries_root == str(canonicalize_for_identity(project_path.parent / "shared-libraries"))

    @pytest.mark.asyncio
    async def test_child_and_parent_report_the_same_libraries_root(self, pm: ProjectManager, tmp_path: Path) -> None:
        """An inherited `libraries_dir` anchors to the DECLARING ancestor, so the whole tree agrees.

        This is the point of inheriting the field: one shared libraries tree that is downloaded once,
        not one copy per child. A child anchoring the parent's `./libraries` to its OWN directory would
        silently give every child a private tree.
        """
        base_path = (tmp_path / "base" / "griptape-nodes-project.yml").resolve()
        child_path = (tmp_path / "base" / "shots" / "griptape-nodes-project.yml").resolve()
        files = {
            base_path: 'project_template_schema_version: "0.3.3"\nname: Base\nlibraries_dir: "./libraries"\n',
            child_path: (
                'project_template_schema_version: "0.3.3"\n'
                "name: Child\n"
                f'parent_project_path: "{base_path.as_posix()}"\n'
            ),
        }

        by_path = await self._load_then_list(pm, files, [base_path, child_path])

        expected = str(canonicalize_for_identity(base_path.parent / "libraries"))
        assert by_path[str(base_path)].libraries_root == expected
        assert by_path[str(child_path)].libraries_root == expected

    @pytest.mark.asyncio
    async def test_nothing_declared_falls_back_to_the_global_workspace_default(
        self, pm: ProjectManager, tmp_path: Path, global_workspace: Path
    ) -> None:
        """With no declaration anywhere, both paths come from the engine's global workspace."""
        project_path = (tmp_path / "plain" / "griptape-nodes-project.yml").resolve()
        files = {project_path: 'project_template_schema_version: "0.3.3"\nname: Plain\ndirectories: {}\n'}

        by_path = await self._load_then_list(pm, files, [project_path])

        info = by_path[str(project_path)]
        assert info.workspace_dir == str(global_workspace)
        assert info.libraries_root == str(global_workspace / "libraries")

    @pytest.mark.asyncio
    async def test_libraries_directory_config_value_is_honored(
        self, pm: ProjectManager, mock_config: Mock, tmp_path: Path, global_workspace: Path
    ) -> None:
        """The nothing-declared default reads `libraries_directory` from the TARGET's own config view.

        A config layer that re-points `libraries_directory` has to be honored, and it has to be read
        from the layers the target project would activate with -- which is what
        `compute_project_provisioning_config` computes -- rather than the currently merged view.
        """
        mock_config.compute_project_provisioning_config.return_value = {"libraries_directory": "custom-libs"}
        project_path = (tmp_path / "plain" / "griptape-nodes-project.yml").resolve()
        files = {project_path: 'project_template_schema_version: "0.3.3"\nname: Plain\ndirectories: {}\n'}

        by_path = await self._load_then_list(pm, files, [project_path])

        assert by_path[str(project_path)].libraries_root == str(global_workspace / "custom-libs")

    @pytest.mark.asyncio
    async def test_declared_workspace_dir_wins_and_is_reported(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project's own `workspace_dir` is the highest-priority source and is what gets reported."""
        project_path = (tmp_path / "selfcontained" / "griptape-nodes-project.yml").resolve()
        files = {project_path: 'project_template_schema_version: "0.3.3"\nname: Self Contained\nworkspace_dir: "./"\n'}

        by_path = await self._load_then_list(pm, files, [project_path])

        info = by_path[str(project_path)]
        assert info.workspace_dir == str(project_path.parent.resolve())
        # Nothing declares libraries_dir, so they land under the GLOBAL workspace, not this project's
        # own workspace -- the libraries default is deliberately engine-global.
        assert info.libraries_root is not None

    @pytest.mark.asyncio
    async def test_system_defaults_entry_reports_no_paths(self, pm: ProjectManager) -> None:
        """The built-in defaults have no backing file, declare nothing, and are never activated."""
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            ListProjectTemplatesResultSuccess,
        )

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            mock_engine.ahandle_request = self._file_router({})
            pm._load_system_defaults()
            listing = await pm.on_list_project_templates_request(
                ListProjectTemplatesRequest(include_system_builtins=True)
            )

        assert isinstance(listing, ListProjectTemplatesResultSuccess)
        file_backed = [info for info in listing.successfully_loaded if info.project_file_path is None]
        assert len(file_backed) == 1
        assert file_backed[0].workspace_dir is None
        assert file_backed[0].libraries_root is None

    @pytest.mark.asyncio
    async def test_answers_do_not_depend_on_which_project_is_open(self, mock_config: Mock, tmp_path: Path) -> None:
        """Contamination guard: one project's reported paths never move because another one is active.

        The live workspace/libraries ladders read the CURRENT project's config layers. Reporting from
        those would make the answer for project B depend on A being open -- the defect that got the
        first attempt at this rejected. So the live layers are stubbed here to point somewhere
        obviously wrong, and the listing is taken with each project active in turn.
        """
        first_path = (tmp_path / "first" / "griptape-nodes-project.yml").resolve()
        second_path = (tmp_path / "second" / "griptape-nodes-project.yml").resolve()
        files = {
            first_path: 'project_template_schema_version: "0.3.3"\nname: First\nlibraries_dir: "./first-libs"\n',
            second_path: 'project_template_schema_version: "0.3.3"\nname: Second\nlibraries_dir: "./second-libs"\n',
        }
        # If the listing read the live layers instead of the target's own, these would leak in.
        mock_config.project_config = {"workspace_directory": str(tmp_path / "hijacked-workspace")}
        mock_config.env_config = {"workspace_directory": str(tmp_path / "hijacked-workspace")}

        answers = []
        for active_project_id in [None, str(first_path), str(second_path)]:
            fresh_pm = ProjectManager(Mock(), mock_config, Mock())
            by_path = await self._load_then_list(fresh_pm, files, [first_path, second_path])
            if active_project_id is not None:
                fresh_pm._current_project_id = active_project_id
                by_path = await self._load_then_list(fresh_pm, files, [])
            answers.append({path: (info.workspace_dir, info.libraries_root) for path, info in by_path.items()})

        assert answers[0] == answers[1] == answers[2]
        assert answers[0][str(first_path)][1] == str(canonicalize_for_identity(first_path.parent / "first-libs"))
        assert answers[0][str(second_path)][1] == str(canonicalize_for_identity(second_path.parent / "second-libs"))


class TestSnapshotLibraryConfig:
    """`_snapshot_library_config` powers conditional reload: same config skips the deep reset."""

    @staticmethod
    def _pm_reading(values: dict[str, object], *, workspace_path: str = "/workspace") -> ProjectManager:
        mock_config_manager = Mock()
        mock_config_manager.get_config_value.side_effect = lambda key, default=None: values.get(key, default)
        mock_config_manager.workspace_path = Path(workspace_path)
        # A bare Mock repr embeds id(), which GC can reuse across managers.
        mock_config_manager.resolved_libraries_root.return_value = Path(workspace_path) / "libraries"
        return ProjectManager(Mock(), mock_config_manager, Mock())

    def test_identical_config_snapshots_are_equal(self) -> None:
        from griptape_nodes.retained_mode.managers.settings import (
            LIBRARIES_TO_REGISTER_KEY,
            REQUIRES_ENGINE_KEY,
        )

        pm = self._pm_reading({LIBRARIES_TO_REGISTER_KEY: ["a", "b"], REQUIRES_ENGINE_KEY: ">=0.5,<0.6"})

        assert pm._snapshot_library_config() == pm._snapshot_library_config()

    def test_changed_library_list_changes_snapshot(self) -> None:
        from griptape_nodes.retained_mode.managers.settings import LIBRARIES_TO_REGISTER_KEY

        before = self._pm_reading({LIBRARIES_TO_REGISTER_KEY: ["a"]})._snapshot_library_config()
        after = self._pm_reading({LIBRARIES_TO_REGISTER_KEY: ["a", "b"]})._snapshot_library_config()

        assert before != after

    def test_requires_engine_only_change_changes_snapshot(self) -> None:
        from griptape_nodes.retained_mode.managers.settings import REQUIRES_ENGINE_KEY

        before = self._pm_reading({REQUIRES_ENGINE_KEY: ">=0.5,<0.6"})._snapshot_library_config()
        after = self._pm_reading({REQUIRES_ENGINE_KEY: ">=0.6,<0.7"})._snapshot_library_config()

        assert before != after

    def test_workspace_only_change_changes_snapshot(self) -> None:
        # libraries_directory is workspace-relative, so two projects with identical
        # config strings but different workspaces resolve to different on-disk
        # libraries/ trees and must still reload.
        values: dict[str, object] = {"libraries_directory": "libraries"}
        before = self._pm_reading(values, workspace_path="/ws-a")._snapshot_library_config()
        after = self._pm_reading(values, workspace_path="/ws-b")._snapshot_library_config()

        assert before != after


class TestActivateWorkspaceProject:
    """`on_activate_workspace_project_request`: the app's boot-time pre-activation seam."""

    VALID_PROJECT_YAML = """\
project_template_schema_version: "0.1.0"
name: Workspace Project
situations:
  save_node_output:
    macro: "{outputs}/custom/{file_name_base}.{file_extension}"
    policy:
      on_collision: create_new
      create_dirs: true
"""

    def _setup_system_defaults(self, pm: ProjectManager, workspace_dir: str = "/workspace") -> None:
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, ProjectInfo

        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)

        project_info = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,
            project_base_dir=Path(workspace_dir),
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = project_info
        pm._current_project_id = SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_no_workspace_project_is_success_noop(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """No resolvable project file: Success, system defaults stay active (a no-op is not a failure)."""
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        result = await project_manager_with_empty_config.on_activate_workspace_project_request(
            ActivateWorkspaceProjectRequest()
        )

        assert isinstance(result, ActivateWorkspaceProjectResultSuccess)
        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    def _configure_project_file(self, pm: ProjectManager, tmp_path: Path, project_file: Path) -> None:
        """Set up system defaults and a workspace project, with `project_file` pointing at `project_file`."""
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(pm, str(tmp_path))
        (tmp_path / WORKSPACE_PROJECT_FILE).write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return str(project_file)
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast("Mock", pm._config_manager).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", pm._config_manager).workspace_path = tmp_path

    async def _activate(self, pm: ProjectManager, *, fail_if_project_file_missing: bool) -> object:
        from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectRequest

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            request = ActivateWorkspaceProjectRequest(fail_if_project_file_missing=fail_if_project_file_missing)
            return await pm.on_activate_workspace_project_request(request)

    @pytest.mark.asyncio
    async def test_missing_project_file_fails_when_requested(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """With the flag, a project_file naming a missing file fails instead of using the workspace project."""
        from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectResultFailure
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        missing_project_path = tmp_path / "unmounted" / "griptape-nodes-project.yml"
        self._configure_project_file(project_manager_with_empty_config, tmp_path, missing_project_path)

        result = await self._activate(project_manager_with_empty_config, fail_if_project_file_missing=True)

        assert isinstance(result, ActivateWorkspaceProjectResultFailure)
        assert str(missing_project_path) in str(result.result_details)
        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_missing_project_file_falls_back_by_default(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """Without the flag, a project_file naming a missing file falls back to the workspace project."""
        from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectResultSuccess
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._configure_project_file(
            project_manager_with_empty_config, tmp_path, tmp_path / "unmounted" / WORKSPACE_PROJECT_FILE
        )

        result = await self._activate(project_manager_with_empty_config, fail_if_project_file_missing=False)

        assert isinstance(result, ActivateWorkspaceProjectResultSuccess)
        assert project_manager_with_empty_config._current_project_id == str(tmp_path / WORKSPACE_PROJECT_FILE)

    @pytest.mark.asyncio
    async def test_existing_project_file_activates_when_flag_set(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """With the flag, a project_file naming an existing file is activated."""
        from griptape_nodes.retained_mode.events.project_events import ActivateWorkspaceProjectResultSuccess

        configured_project_path = tmp_path / "configured" / "griptape-nodes-project.yml"
        configured_project_path.parent.mkdir()
        configured_project_path.write_text(self.VALID_PROJECT_YAML)
        self._configure_project_file(project_manager_with_empty_config, tmp_path, configured_project_path)

        result = await self._activate(project_manager_with_empty_config, fail_if_project_file_missing=True)

        assert isinstance(result, ActivateWorkspaceProjectResultSuccess)
        assert project_manager_with_empty_config._current_project_id == str(configured_project_path)

    @pytest.mark.asyncio
    async def test_resolvable_workspace_project_activates(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A resolvable workspace project is activated and returns Success."""
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(self.VALID_PROJECT_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.VALID_PROJECT_YAML)
            mock_file_cls.return_value = mock_file_instance

            result = await project_manager_with_empty_config.on_activate_workspace_project_request(
                ActivateWorkspaceProjectRequest()
            )

        assert isinstance(result, ActivateWorkspaceProjectResultSuccess)
        assert project_manager_with_empty_config._current_project_id == str(workspace_project_path)

    @pytest.mark.asyncio
    async def test_unloadable_workspace_project_is_failure(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A project file that resolves but fails to load returns Failure (still on system defaults).

        The seed loads through _load_and_cache_project_template (ReadFileRequest). A directory
        at the seed path passes the existence check but fails the file read, so activation
        never takes and the handler returns Failure.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # A directory at the seed path exists (path resolves) but cannot be read as a file.
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.mkdir()

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        result = await project_manager_with_empty_config.on_activate_workspace_project_request(
            ActivateWorkspaceProjectRequest()
        )

        assert isinstance(result, ActivateWorkspaceProjectResultFailure)
        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_malformed_yaml_workspace_project_is_failure_with_detail(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """A project file whose YAML can't be parsed returns Failure carrying the detail, never raises.

        Exercises the reworked failure signaling: _load_workspace_project returns a detail
        string (rather than the handler inferring failure from a current-project read-back),
        and the handler surfaces it in the result_details. The read-back inference is gone,
        so this path must not depend on _current_project_id staying on system defaults.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        # Malformed YAML on disk: the delegated loader reads it via ReadFileRequest and
        # fails to parse it, so the handler surfaces the failure detail.
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text("not: valid: yaml: : :\n  - broken")

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        result = await project_manager_with_empty_config.on_activate_workspace_project_request(
            ActivateWorkspaceProjectRequest()
        )

        assert isinstance(result, ActivateWorkspaceProjectResultFailure)
        assert str(workspace_project_path) in str(result.result_details)
        assert "Failed because" in str(result.result_details)

    @pytest.mark.asyncio
    async def test_flawed_workspace_project_refused_at_boot_stays_on_system_defaults(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A boot-time gate refusal leaves the engine exactly where it was: on system defaults.

        The workspace project loads FLAWED (unresolvable libraries_dir) and the activation gate
        refuses it before _current_project_id or any config layer moves. If the refusal landed
        after those mutations instead, boot would finish with the refused project current --
        on_app_initialization_complete reads _current_project_id to decide whether an explicit
        project was selected, and a leftover id makes it skip the system-defaults fallback.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, WORKSPACE_PROJECT_FILE

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))
        monkeypatch.delenv("GTN_BOOT_LIBS", raising=False)

        flawed_yaml = (
            'project_template_schema_version: "0.3.3"\n'
            "name: Broken Boot Project\n"
            'libraries_dir: "${GTN_BOOT_LIBS}/shared-libraries"\n'
        )
        workspace_project_path = tmp_path / WORKSPACE_PROJECT_FILE
        workspace_project_path.write_text(flawed_yaml)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=flawed_yaml)
            mock_file_cls.return_value = mock_file_instance

            result = await project_manager_with_empty_config.on_activate_workspace_project_request(
                ActivateWorkspaceProjectRequest()
            )

        assert isinstance(result, ActivateWorkspaceProjectResultFailure)
        assert "declared paths cannot be resolved" in str(result.result_details)
        assert "no value is set for GTN_BOOT_LIBS" in str(result.result_details)
        assert project_manager_with_empty_config._current_project_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_activate_child_seed_resolves_id_parent_registered_only_in_config(
        self, project_manager_with_empty_config: ProjectManager, tmp_path: Path
    ) -> None:
        """The app-orchestrator seam resolves a child seed's id-parent that is only registered.

        This is the seam GUI boot drives (on_activate_workspace_project_request runs before
        _load_registered_projects, so the live registry is empty). The seed's parent chain
        must still resolve via the boot id-index that _load_workspace_project builds, so a
        child whose parent lives only in projects_to_register inherits the parent's
        directories on boot rather than silently dropping them.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ActivateWorkspaceProjectRequest,
            ActivateWorkspaceProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        self._setup_system_defaults(project_manager_with_empty_config, str(tmp_path))

        parent_dir = tmp_path / "parent"
        parent_dir.mkdir()
        parent_path = parent_dir / "griptape-nodes-project.yml"
        parent_path.write_text(
            "project_template_schema_version: '1.0.0'\n"
            "name: Parent\n"
            "id: parent-abc\n"
            "directories:\n"
            "  prompts:\n"
            "    path_macro: prompts\n"
        )

        # Child is the workspace-dir seed; only the parent is in projects_to_register, so
        # it is NOT in the live registry when the seam runs.
        child_path = tmp_path / WORKSPACE_PROJECT_FILE
        child_path.write_text(
            "project_template_schema_version: '1.0.0'\nname: Child\nid: child-xyz\nparent_project_id: 'parent-abc'\n"
        )

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == "project_file":
                return None
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(parent_path)]
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast(
            "Mock", project_manager_with_empty_config._config_manager
        ).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", project_manager_with_empty_config._config_manager).workspace_path = tmp_path
        cast("Mock", project_manager_with_empty_config._config_manager).read_config_file.return_value = {}

        result = await project_manager_with_empty_config.on_activate_workspace_project_request(
            ActivateWorkspaceProjectRequest()
        )

        assert isinstance(result, ActivateWorkspaceProjectResultSuccess)
        assert project_manager_with_empty_config._current_project_id == "child-xyz"
        child_info = project_manager_with_empty_config._successfully_loaded_project_templates["child-xyz"]
        assert "prompts" in child_info.template.directories
        # The boot id-index is boot-only and cleared once the seed load finishes.
        assert project_manager_with_empty_config._boot_id_to_file_path == {}


class TestProjectId:
    """Tests for opaque project ids (internal#110) and id-based parent links (engine#4806).

    An explicit `id` in the YAML becomes the registry key; a legacy file with no
    id falls back to its canonical path string. Ids are looked up verbatim (never
    canonicalized), and id-based parent links are located through the registry so
    a shared file embeds no machine-specific path.
    """

    EXPLICIT_ID_YAML = """\
project_template_schema_version: "0.3.3"
id: "11111111-2222-3333-4444-555555555555"
name: Explicit Id Project
directories:
  child_outputs:
    path_macro: "{workspace_dir}/child_outputs"
"""

    LEGACY_NO_ID_YAML = """\
project_template_schema_version: "0.3.3"
name: Legacy Project
directories:
  legacy_outputs:
    path_macro: "{workspace_dir}/legacy_outputs"
"""

    PARENT_WITH_ID_YAML = """\
project_template_schema_version: "0.3.3"
id: "parent-id-aaaa"
name: Parent Project
directories:
  shared_outputs:
    path_macro: "{workspace_dir}/shared_outputs"
"""

    CHILD_BY_PARENT_ID_YAML = """\
project_template_schema_version: "0.3.3"
id: "child-id-bbbb"
name: Child Project
parent_project_id: "parent-id-aaaa"
directories:
  child_outputs:
    path_macro: "{workspace_dir}/child_outputs"
"""

    CHILD_MISSING_PARENT_ID_YAML = """\
project_template_schema_version: "0.3.3"
id: "child-id-cccc"
name: Orphan Child
parent_project_id: "ghost-parent-id"
"""

    @pytest.fixture
    def pm(self, tmp_path: Path) -> ProjectManager:
        mock_event_manager = Mock()
        mock_event_manager.evaluate_authorization_checkpoint.return_value = None
        mock_event_manager.abroadcast_app_event = AsyncMock()
        mock_config_manager = Mock()
        mock_config_manager.project_config = {}
        mock_config_manager.env_config = {}
        mock_config_manager.merged_config = {}

        # Return each call's own `default` so per-key types stay correct: a
        # set-current activation reaches _snapshot_library_config, which reads
        # `libraries_directory` as a string (default="") and the library lists as
        # lists. A blanket return_value would feed Path() a list and crash.
        def get_config_value(_key: str, *_args: object, default: object = None, **_kwargs: object) -> object:
            return default

        mock_config_manager.get_config_value.side_effect = get_config_value
        mock_config_manager.workspace_path = tmp_path
        return ProjectManager(mock_event_manager, mock_config_manager, Mock())

    @staticmethod
    def _file_router(files: dict[Path, str]) -> AsyncMock:
        """Build an `ahandle_request` mock that returns YAML by file path.

        Mirrors `TestProjectParentChain._file_router`: unknown paths return a
        FILE_NOT_FOUND failure so the load handler treats them as MISSING.
        """
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        async def route(request: object) -> object:
            file_path = Path(getattr(request, "file_path", ""))
            content = files.get(file_path)
            if content is None:
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND,
                    result_details=f"missing: {file_path}",
                )
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        return AsyncMock(side_effect=route)

    @pytest.mark.asyncio
    async def test_explicit_id_keys_registry_by_id(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A project declaring an `id` is keyed in the registry by that id, not its path."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_path = (tmp_path / "explicit.yml").resolve()
        files = {project_path: self.EXPLICIT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        explicit_id = "11111111-2222-3333-4444-555555555555"
        assert result.project_id == explicit_id
        assert explicit_id in pm._successfully_loaded_project_templates
        # The path is now only a locator, carried on the ProjectInfo.
        assert pm._successfully_loaded_project_templates[explicit_id].project_file_path == project_path
        # The path string must NOT be a registry key.
        assert str(project_path) not in pm._successfully_loaded_project_templates
        # Status is still tracked by path.
        assert project_path in pm._registered_template_status

    @pytest.mark.asyncio
    async def test_legacy_no_id_keys_registry_by_canonical_path(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A legacy file with no `id` falls back to its canonical path string as the id."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_path = (tmp_path / "legacy.yml").resolve()
        files = {project_path: self.LEGACY_NO_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

        assert isinstance(result, LoadProjectTemplateResultSuccess)
        assert result.project_id == str(project_path)
        assert str(project_path) in pm._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_duplicate_id_across_two_paths_fails_closed(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Two different files with the same id: the second load fails and names both paths."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
            LoadProjectTemplateResultSuccess,
        )

        path_a = (tmp_path / "a.yml").resolve()
        path_b = (tmp_path / "b.yml").resolve()
        files = {path_a: self.EXPLICIT_ID_YAML, path_b: self.EXPLICIT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            first = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=path_a))
            second = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=path_b))

        assert isinstance(first, LoadProjectTemplateResultSuccess)
        assert isinstance(second, LoadProjectTemplateResultFailure)
        # The failure names BOTH files so the user can find the collision.
        assert str(path_a) in str(second.result_details)
        assert str(path_b) in str(second.result_details)
        # The original entry is untouched: it still points at the first file.
        explicit_id = "11111111-2222-3333-4444-555555555555"
        assert pm._successfully_loaded_project_templates[explicit_id].project_file_path == path_a

    @pytest.mark.asyncio
    async def test_same_file_reload_is_no_op_refresh(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Reloading the SAME file (same id, same path) refreshes rather than colliding."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_path = (tmp_path / "explicit.yml").resolve()
        files = {project_path: self.EXPLICIT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            first = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))
            second = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))

        assert isinstance(first, LoadProjectTemplateResultSuccess)
        assert isinstance(second, LoadProjectTemplateResultSuccess)
        explicit_id = "11111111-2222-3333-4444-555555555555"
        # Still exactly one registry entry for the id.
        assert list(pm._successfully_loaded_project_templates.keys()).count(explicit_id) == 1

    @pytest.mark.asyncio
    async def test_set_current_with_guid_resolves_verbatim(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Regression: a GUID id is looked up verbatim, not canonicalized as a path."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        guid = "deadbeef-0000-1111-2222-333344445555"
        project_file = tmp_path / "project.yml"
        project_file.touch()
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)
        pm._successfully_loaded_project_templates[guid] = ProjectInfo(
            project_id=guid,
            project_file_path=project_file,
            project_base_dir=project_file.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        cast("Mock", pm._config_manager).get_config_value.return_value = {}

        result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=guid))

        assert isinstance(result, SetCurrentProjectResultSuccess)
        assert pm._current_project_id == guid
        # The registry lookup by GUID hit, so the project's config was loaded by its dir.
        cast("Mock", pm._config_manager).load_project_config.assert_called_once_with(project_file.parent)

    @pytest.mark.asyncio
    async def test_set_current_none_resolves_system_defaults(self, pm: ProjectManager) -> None:
        """`project_id=None` normalizes to SYSTEM_DEFAULTS_KEY and stays resolvable."""
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        assert SYSTEM_DEFAULTS_KEY in pm._successfully_loaded_project_templates

        result = await pm.on_set_current_project_request(SetCurrentProjectRequest(project_id=None))

        assert isinstance(result, SetCurrentProjectResultSuccess)
        assert pm._current_project_id == SYSTEM_DEFAULTS_KEY

    def test_unregister_guid_clears_registry_status_and_persistence(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Unregistering a GUID-id project clears the id-keyed registry, the path-keyed status, and config."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.events.project_events import (
            UnregisterProjectTemplateRequest,
            UnregisterProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        guid = "feedface-9999-8888-7777-666655554444"
        project_file = (tmp_path / "project.yml").resolve()
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        situation_schemas = pm._parse_situation_macros(DEFAULT_PROJECT_TEMPLATE.situations, validation)
        directory_schemas = pm._parse_directory_macros(DEFAULT_PROJECT_TEMPLATE.directories, validation)
        pm._successfully_loaded_project_templates[guid] = ProjectInfo(
            project_id=guid,
            project_file_path=project_file,
            project_base_dir=project_file.parent,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=validation,
            parsed_situation_schemas=situation_schemas,
            parsed_directory_schemas=directory_schemas,
        )
        pm._registered_template_status[project_file] = validation

        captured: dict[str, object] = {}

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return [str(project_file)]
            return []

        def set_config_value_side_effect(key: str, value: object) -> None:
            captured[key] = value

        cast("Mock", pm._config_manager).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", pm._config_manager).set_config_value.side_effect = set_config_value_side_effect

        result = pm.on_unregister_project_template_request(UnregisterProjectTemplateRequest(project_id=guid))

        assert isinstance(result, UnregisterProjectTemplateResultSuccess)
        assert guid not in pm._successfully_loaded_project_templates
        assert project_file not in pm._registered_template_status
        # The path was filtered out of the persisted path-list.
        assert captured[PROJECTS_TO_REGISTER_KEY] == []

    @pytest.mark.asyncio
    async def test_load_workspace_project_honors_overlay_id(self, pm: ProjectManager, tmp_path: Path) -> None:
        """_load_workspace_project keys the registry by the YAML's explicit id."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import (
            SYSTEM_DEFAULTS_KEY,
            WORKSPACE_PROJECT_FILE,
            ProjectInfo,
        )

        # Seed system defaults so the merge base exists.
        defaults_validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        pm._successfully_loaded_project_templates[SYSTEM_DEFAULTS_KEY] = ProjectInfo(
            project_id=SYSTEM_DEFAULTS_KEY,
            project_file_path=None,
            project_base_dir=tmp_path,
            template=DEFAULT_PROJECT_TEMPLATE,
            validation=defaults_validation,
            parsed_situation_schemas=pm._parse_situation_macros(
                DEFAULT_PROJECT_TEMPLATE.situations, defaults_validation
            ),
            parsed_directory_schemas=pm._parse_directory_macros(
                DEFAULT_PROJECT_TEMPLATE.directories, defaults_validation
            ),
        )
        pm._current_project_id = SYSTEM_DEFAULTS_KEY

        workspace_project_path = (tmp_path / WORKSPACE_PROJECT_FILE).resolve()
        workspace_project_path.write_text(self.EXPLICIT_ID_YAML)

        def get_config_value_side_effect(key: str, **_: object) -> str | dict | None:
            if key == "project_file":
                return None
            if "project_workspaces" in key:
                return {}
            return str(tmp_path)

        cast("Mock", pm._config_manager).get_config_value.side_effect = get_config_value_side_effect
        cast("Mock", pm._config_manager).workspace_path = tmp_path

        with patch("griptape_nodes.retained_mode.managers.project_manager.File") as mock_file_cls:
            mock_file_instance = Mock()
            mock_file_instance.aread_text = AsyncMock(return_value=self.EXPLICIT_ID_YAML)
            mock_file_cls.return_value = mock_file_instance

            await pm._load_workspace_project()

        explicit_id = "11111111-2222-3333-4444-555555555555"
        assert pm._current_project_id == explicit_id
        assert explicit_id in pm._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_save_invalidates_id_keyed_cache(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Saving a loaded project pops its id-keyed registry entry (located by path) and path-keyed status."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            SaveProjectTemplateRequest,
            SaveProjectTemplateResultSuccess,
        )

        project_path = (tmp_path / "explicit.yml").resolve()
        files = {project_path: self.EXPLICIT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            load = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_path))
        assert isinstance(load, LoadProjectTemplateResultSuccess)

        explicit_id = "11111111-2222-3333-4444-555555555555"
        assert explicit_id in pm._successfully_loaded_project_templates

        template_data = {
            "project_template_schema_version": "0.3.3",
            "id": explicit_id,
            "name": "Explicit Id Project",
            "parent_project_path": None,
            "situations": {},
            "directories": {"child_outputs": {"name": "child_outputs", "path_macro": "{workspace_dir}/child_outputs"}},
        }
        result = pm.on_save_project_template_request(
            SaveProjectTemplateRequest(project_path=project_path, template_data=template_data)
        )

        assert isinstance(result, SaveProjectTemplateResultSuccess)
        # The id-keyed entry (found via its file path) and the path-keyed status are gone.
        assert explicit_id not in pm._successfully_loaded_project_templates
        assert project_path not in pm._registered_template_status

    @pytest.mark.asyncio
    async def test_id_based_parent_located_via_registry(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A child's parent_project_id is resolved through the live registry (runtime single-file load)."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        parent_path = (tmp_path / "parent.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {parent_path: self.PARENT_WITH_ID_YAML, child_path: self.CHILD_BY_PARENT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            parent = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=parent_path))
            child = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(parent, LoadProjectTemplateResultSuccess)
        assert isinstance(child, LoadProjectTemplateResultSuccess)
        assert child.project_id == "child-id-bbbb"
        # Inherited from the parent located by id.
        assert "shared_outputs" in child.template.directories
        assert "child_outputs" in child.template.directories
        # The portable id link round-trips; no machine-specific path is recorded.
        assert child.template.parent_project_id == "parent-id-aaaa"
        assert child.template.parent_project_path is None

    @pytest.mark.asyncio
    async def test_missing_parent_id_fails_closed(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A child naming an unregistered parent_project_id fails to load and names the id."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultFailure,
        )

        child_path = (tmp_path / "orphan.yml").resolve()
        files = {child_path: self.CHILD_MISSING_PARENT_ID_YAML}
        mock_engine = MagicMock()
        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=child_path))

        assert isinstance(result, LoadProjectTemplateResultFailure)
        # The missing id is named in the validation problems so the user can register it.
        assert any("ghost-parent-id" in problem.message for problem in result.validation.problems)

    @pytest.mark.asyncio
    async def test_boot_loads_child_before_parent_via_id_index(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Boot resolves an id-based parent even when the child is registered first (id->path pre-pass)."""
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        parent_path = (tmp_path / "parent.yml").resolve()
        child_path = (tmp_path / "child.yml").resolve()
        files = {parent_path: self.PARENT_WITH_ID_YAML, child_path: self.CHILD_BY_PARENT_ID_YAML}

        def get_config_value_side_effect(key: str, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                # Child listed BEFORE its parent on purpose.
                return [str(child_path), str(parent_path)]
            if key == "project_file":
                return None
            return []

        cast("Mock", pm._config_manager).get_config_value.side_effect = get_config_value_side_effect

        mock_engine = MagicMock()

        mock_engine.only_open_workflow_or_none.return_value = None
        with patch.object(pm, "_engine", mock_engine):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            mock_engine.ahandle_request = self._file_router(files)
            await pm._load_registered_projects()

        # Both loaded despite the child-before-parent ordering.
        assert "parent-id-aaaa" in pm._successfully_loaded_project_templates
        assert "child-id-bbbb" in pm._successfully_loaded_project_templates
        child_info = pm._successfully_loaded_project_templates["child-id-bbbb"]
        assert "shared_outputs" in child_info.template.directories
        # The transient boot index is cleared once loading finishes.
        assert pm._boot_id_to_file_path == {}


class TestProjectActivationAuthorizationCheckpoint:
    """The license-policy checkpoint wired into project activation."""

    @pytest.mark.asyncio
    async def test_denied_activation_is_rejected_and_leaves_current_project(
        self, project_manager: ProjectManager
    ) -> None:
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = CheckpointDenial(
            failures=(CheckpointFailure(detail="Ask your admin to grant access to acme-prod."),)
        )
        # A denying activation must roll nowhere: _activate_project never runs.
        activate = AsyncMock()
        with patch.object(project_manager, "_activate_project", new=activate):
            result = await project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id="acme-prod")
            )

        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "acme-prod" in str(result.result_details)
        assert "Ask your admin to grant access to acme-prod." in str(result.result_details)
        assert project_manager._current_project_id == SYSTEM_DEFAULTS_KEY
        activate.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_failure_denial_still_yields_a_reason(self, project_manager: ProjectManager) -> None:
        # A hook that misuses the contract by returning a denial with no failures
        # (it should return None to allow) must still produce a reason, not an
        # empty "Failed because: " tail.
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial

        cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = CheckpointDenial(
            failures=()
        )
        activate = AsyncMock()
        with patch.object(project_manager, "_activate_project", new=activate):
            result = await project_manager.on_set_current_project_request(
                SetCurrentProjectRequest(project_id="acme-prod")
            )

        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "Denied by the license policy." in str(result.result_details)
        activate.assert_not_called()

    @pytest.mark.asyncio
    async def test_system_defaults_evaluates_checkpoint(self, project_manager: ProjectManager) -> None:
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY, _ProjectActivationOutcome

        # The engine bakes in no exemption: the rest state is gated like any other
        # project. The consumer allows it (returns None), so activation proceeds.
        checkpoint = cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint
        checkpoint.return_value = None
        outcome = _ProjectActivationOutcome(failure=None, closed_workflows=False)
        with patch.object(project_manager, "_activate_project", new=AsyncMock(return_value=outcome)):
            result = await project_manager.on_set_current_project_request(SetCurrentProjectRequest(project_id=None))

        assert isinstance(result, SetCurrentProjectResultSuccess)
        # The checkpoint is consulted even for the rest state; the policy decides.
        checkpoint.assert_called_once()
        assert checkpoint.call_args.args[0].subject_id == SYSTEM_DEFAULTS_KEY

    @pytest.mark.asyncio
    async def test_system_defaults_denial_blocks_activation(self, project_manager: ProjectManager) -> None:
        from griptape_nodes.retained_mode.events.project_events import (
            SetCurrentProjectRequest,
            SetCurrentProjectResultFailure,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        # A consumer is free to deny even the rest state; the engine enforces that
        # decision rather than exempting the defaults on its own.
        cast("Mock", project_manager._event_manager).evaluate_authorization_checkpoint.return_value = CheckpointDenial(
            failures=(CheckpointFailure(detail="No license covers the default project."),)
        )
        activate = AsyncMock()
        with patch.object(project_manager, "_activate_project", new=activate):
            result = await project_manager.on_set_current_project_request(SetCurrentProjectRequest(project_id=None))

        assert isinstance(result, SetCurrentProjectResultFailure)
        assert "No license covers the default project." in str(result.result_details)
        activate.assert_not_called()


# A minimal but realistic standalone project template used to seed an on-disk
# project base dir for the export/import round-trip tests.
PACKAGING_PROJECT_YAML = """\
"project_template_schema_version": "0.4.0"
"name": "Packaging Test"
"situations":
  "save_node_output":
    "macro": "{outputs}/{file_name_base}.{file_extension}"
    "policy":
      "on_collision": "create_new"
      "create_dirs": true
"directories":
  "inputs":
    "path_macro": "inputs"
  "outputs":
    "path_macro": "outputs"
"""


def _write_project_with_id(
    project_file: Path, *, project_id: str | None = None, parent_project_id: str | None = None
) -> Path:
    """Write a minimal project file that declares `project_id` and `parent_project_id` when given."""
    lines = ['project_template_schema_version: "0.3.3"', f'name: "{project_file.parent.name}"']
    if project_id is not None:
        lines.append(f'id: "{project_id}"')
    if parent_project_id is not None:
        lines.append(f'parent_project_id: "{parent_project_id}"')
    project_file.parent.mkdir(parents=True, exist_ok=True)
    project_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return project_file


class TestEnsureProjectLoaded:
    """A worker adopting its orchestrator's project resolves the id on its own machine.

    The id names the project; each machine maps it to its own file through the projects it has
    registered: the seed (project_file, else the workspace default), projects_to_register files, and
    files under its directories. Adoption runs before the worker's own boot loads any of them.
    """

    @pytest.mark.asyncio
    async def test_a_seed_with_a_custom_id_is_loaded(self, engine: Engine, tmp_path: Path) -> None:
        seed = _write_project_with_id(tmp_path / "seed" / "griptape-nodes-project.yml", project_id="proj-seed")
        engine.config_manager.set_config_value("project_file", str(seed))
        pm = engine.project_manager

        assert await pm.ensure_project_loaded("proj-seed") is True
        assert pm._successfully_loaded_project_templates["proj-seed"].project_file_path == seed.resolve()

    @pytest.mark.asyncio
    async def test_a_seed_whose_id_is_its_path_is_loaded(self, engine: Engine, tmp_path: Path) -> None:
        seed = _write_project_base_dir(tmp_path / "proj")
        engine.config_manager.set_config_value("project_file", str(seed))
        project_id = str(canonicalize_for_identity(seed))

        assert await engine.project_manager.ensure_project_loaded(project_id) is True

    @pytest.mark.asyncio
    async def test_a_workspace_default_seed_with_an_id_is_loaded(self, engine: Engine, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        _write_project_with_id(workspace / "griptape-nodes-project.yml", project_id="proj-workspace")
        engine.config_manager.set_config_value("workspace_directory", str(workspace))

        assert await engine.project_manager.ensure_project_loaded("proj-workspace") is True

    @pytest.mark.asyncio
    async def test_a_project_under_a_registered_directory_is_loaded(self, engine: Engine, tmp_path: Path) -> None:
        _write_project_with_id(tmp_path / "shows" / "show-a" / "griptape-nodes-project.yml", project_id="proj-dir")
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(tmp_path / "shows")])

        assert await engine.project_manager.ensure_project_loaded("proj-dir") is True

    @pytest.mark.asyncio
    async def test_only_the_adopted_project_is_loaded(self, engine: Engine, tmp_path: Path) -> None:
        wanted = _write_project_with_id(tmp_path / "a" / "griptape-nodes-project.yml", project_id="proj-a")
        other = _write_project_with_id(tmp_path / "b" / "griptape-nodes-project.yml", project_id="proj-b")
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(wanted), str(other)])
        pm = engine.project_manager

        assert await pm.ensure_project_loaded("proj-a") is True
        assert "proj-b" not in pm._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_an_unregistered_id_reports_absent_and_loads_nothing(self, engine: Engine, tmp_path: Path) -> None:
        listed = _write_project_with_id(tmp_path / "a" / "griptape-nodes-project.yml", project_id="proj-a")
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(listed)])
        pm = engine.project_manager
        loaded_before = set(pm._successfully_loaded_project_templates)

        assert await pm.ensure_project_loaded("proj-elsewhere") is False
        assert set(pm._successfully_loaded_project_templates) == loaded_before
        assert pm._boot_id_to_file_path == {}

    @pytest.mark.asyncio
    async def test_an_unregistered_project_file_path_is_not_an_id(self, engine: Engine, tmp_path: Path) -> None:
        """A path id names a project only on the machine that registered it, so a stray file is not one."""
        stray = _write_project_base_dir(tmp_path / "stray")

        assert await engine.project_manager.ensure_project_loaded(str(canonicalize_for_identity(stray))) is False

    @pytest.mark.asyncio
    async def test_a_duplicate_id_resolves_to_the_seed(self, engine: Engine, tmp_path: Path) -> None:
        """Boot loads the seed first and refuses the duplicate, so adoption must pick the same file."""
        seed = _write_project_with_id(tmp_path / "seed" / "griptape-nodes-project.yml", project_id="proj-dup")
        listed = _write_project_with_id(tmp_path / "listed" / "griptape-nodes-project.yml", project_id="proj-dup")
        engine.config_manager.set_config_value("project_file", str(seed))
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(listed)])
        pm = engine.project_manager

        assert (await pm._build_id_index())["proj-dup"] == seed.resolve()
        assert await pm.ensure_project_loaded("proj-dup") is True
        assert pm._successfully_loaded_project_templates["proj-dup"].project_file_path == seed.resolve()

    @pytest.mark.asyncio
    async def test_a_parent_under_a_registered_directory_resolves_by_id(self, engine: Engine, tmp_path: Path) -> None:
        _write_project_with_id(tmp_path / "bases" / "base" / "griptape-nodes-project.yml", project_id="proj-base")
        child = _write_project_with_id(
            tmp_path / "child" / "griptape-nodes-project.yml", project_id="proj-child", parent_project_id="proj-base"
        )
        engine.config_manager.set_config_value("project_file", str(child))
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(tmp_path / "bases")])

        assert await engine.project_manager.ensure_project_loaded("proj-child") is True

    @pytest.mark.asyncio
    async def test_a_boot_index_another_loader_built_survives_adoption(self, engine: Engine, tmp_path: Path) -> None:
        """An adoption during a loader's run leaves that loader's index for it to use and clear."""
        _write_project_with_id(tmp_path / "a" / "griptape-nodes-project.yml", project_id="proj-a")
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(tmp_path / "a")])
        pm = engine.project_manager
        await pm._build_boot_id_index()
        loaders_index = pm._boot_id_to_file_path

        assert await pm.ensure_project_loaded("proj-a") is True
        assert pm._boot_id_index_built is True
        assert pm._boot_id_to_file_path is loaders_index


class TestRegisteredDirectoryParentAtBoot:
    """Boot resolves an id-based parent that only a registered directory holds."""

    @pytest.mark.asyncio
    async def test_a_listed_child_loads_before_its_directory_parent(self, engine: Engine, tmp_path: Path) -> None:
        _write_project_with_id(tmp_path / "bases" / "base" / "griptape-nodes-project.yml", project_id="proj-base")
        child = _write_project_with_id(
            tmp_path / "child" / "griptape-nodes-project.yml", project_id="proj-child", parent_project_id="proj-base"
        )
        # The child file is loaded before the directory is scanned.
        engine.config_manager.set_config_value(PROJECTS_TO_REGISTER_KEY, [str(child), str(tmp_path / "bases")])
        pm = engine.project_manager

        await pm._load_registered_projects()

        assert "proj-child" in pm._successfully_loaded_project_templates
        assert "proj-base" in pm._successfully_loaded_project_templates


class TestOfflineResolversIgnoreUnregisteredPaths:
    """The offline resolvers resolve an id only through this machine's registered projects."""

    @pytest.mark.asyncio
    async def test_an_unregistered_project_file_path_resolves_no_workspace(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        stray = _write_project_base_dir(tmp_path / "stray")

        resolved = await engine.project_manager.resolve_workspace_dir_for_project_id(
            str(canonicalize_for_identity(stray))
        )

        assert resolved is None


def _write_project_base_dir(base_dir: Path, adjacent_config: dict | None = None) -> Path:
    """Write a minimal project base dir (template + adjacent config + an asset).

    Returns the path to the project YAML, ready to hand to
    on_load_project_template_request.
    """
    import json

    base_dir.mkdir(parents=True, exist_ok=True)
    project_yaml = base_dir / "griptape-nodes-project.yml"
    project_yaml.write_text(PACKAGING_PROJECT_YAML, encoding="utf-8")
    (base_dir / "griptape_nodes_config.json").write_text(json.dumps(adjacent_config or {}), encoding="utf-8")
    inputs_dir = base_dir / "inputs"
    inputs_dir.mkdir()
    (inputs_dir / "asset.txt").write_text("asset-contents", encoding="utf-8")
    return project_yaml


def _download_config(git_url: str, version: str, name: str) -> dict:
    """An adjacent-config dict declaring a single libraries_to_download entry."""
    return {
        "app_events": {
            "on_app_initialization_complete": {
                "libraries_to_download": [{"git_url": git_url, "version": version, "name": name}],
                "libraries_to_register": [],
            }
        }
    }


def _register_config(register_path: str) -> dict:
    """An adjacent-config dict declaring a single libraries_to_register entry."""
    return {
        "app_events": {
            "on_app_initialization_complete": {
                "libraries_to_download": [],
                "libraries_to_register": [register_path],
            }
        }
    }


class TestClassifyLibraries:
    """Test classify_libraries partitions download vs register libs."""

    def test_download_entry_is_referenced(self, tmp_path: Path) -> None:
        """A libraries_to_download entry is REFERENCE: pin kept, no source copy."""
        from griptape_nodes.retained_mode.publishing.project_packager import classify_libraries

        config = _download_config("https://example.com/lib.git", "v1.2.3", "remote_lib")
        classification = classify_libraries(config, tmp_path)

        assert len(classification.referenced) == 1
        referenced = classification.referenced[0]
        assert referenced.git_url == "https://example.com/lib.git"
        assert referenced.version == "v1.2.3"
        assert referenced.name == "remote_lib"
        assert classification.copied == []

    def test_register_directory_entry_is_copied(self, tmp_path: Path) -> None:
        """A libraries_to_register dir entry is COPY_LOCAL with its dir recorded."""
        from griptape_nodes.retained_mode.publishing.project_packager import classify_libraries

        lib_dir = tmp_path / "mylib"
        lib_dir.mkdir()
        (lib_dir / "griptape_nodes_library.json").write_text('{"name": "mylib"}', encoding="utf-8")

        classification = classify_libraries(_register_config(str(lib_dir)), tmp_path)

        assert classification.referenced == []
        assert len(classification.copied) == 1
        local = classification.copied[0]
        assert local.containing_dir == lib_dir.resolve()
        # A directory registration copies the dir itself; no file-within-dir.
        assert local.path_within_containing_dir is None

    def test_register_json_file_entry_records_containing_dir(self, tmp_path: Path) -> None:
        """A libraries_to_register JSON-file entry copies its parent dir, tracking the file."""
        from griptape_nodes.retained_mode.publishing.project_packager import classify_libraries

        lib_dir = tmp_path / "mylib"
        lib_dir.mkdir()
        library_json = lib_dir / "griptape_nodes_library.json"
        library_json.write_text('{"name": "mylib"}', encoding="utf-8")

        classification = classify_libraries(_register_config(str(library_json)), tmp_path)

        assert len(classification.copied) == 1
        local = classification.copied[0]
        assert local.containing_dir == lib_dir.resolve()
        assert local.path_within_containing_dir == "griptape_nodes_library.json"

    def test_missing_register_entry_is_skipped_and_reported(self, tmp_path: Path) -> None:
        """A register entry whose source is missing is not copied but is reported."""
        from griptape_nodes.retained_mode.publishing.project_packager import (
            classify_libraries,
            find_missing_local_libraries,
        )

        config = _register_config(str(tmp_path / "does_not_exist.json"))

        classification = classify_libraries(config, tmp_path)
        missing = find_missing_local_libraries(config, tmp_path)

        assert classification.copied == []
        assert missing == [str(tmp_path / "does_not_exist.json")]


class TestExportProject:
    """Test on_export_project_request packages a loaded project to a portable .zip."""

    def test_export_not_loaded_project_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Exporting an unregistered project id returns a Failure."""
        from griptape_nodes.retained_mode.events.project_events import ExportProjectRequest, ExportProjectResultFailure

        pm = engine.project_manager
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id="not-a-real-project", destination_path=tmp_path / "out.zip")
        )
        assert isinstance(result, ExportProjectResultFailure)

    def test_export_system_defaults_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Exporting the file-less system defaults project returns a Failure."""
        from griptape_nodes.retained_mode.events.project_events import ExportProjectRequest, ExportProjectResultFailure
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        pm = engine.project_manager
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=SYSTEM_DEFAULTS_KEY, destination_path=tmp_path / "out.zip")
        )
        assert isinstance(result, ExportProjectResultFailure)

    @pytest.mark.asyncio
    async def test_export_missing_destination_dir_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Exporting to a destination whose parent dir is missing returns a Failure."""
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultFailure,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        result = pm.on_export_project_request(
            ExportProjectRequest(
                project_id=load_result.project_id,
                destination_path=tmp_path / "no_such_dir" / "out.zip",
            )
        )
        assert isinstance(result, ExportProjectResultFailure)

    @pytest.mark.asyncio
    async def test_export_referenced_library_round_trip(self, engine: Engine, tmp_path: Path) -> None:
        """A download lib is referenced (config only), assets travel, .env never does.

        Also asserts a known secret value never leaks into the archive bytes and
        that required_secret_keys carries KEY NAMES only.
        """
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.publishing.project_packager import (
            ADJACENT_CONFIG_FILENAME,
            MANIFEST_FILENAME,
            PROJECT_TEMPLATE_FILENAME,
        )

        pm = engine.project_manager
        base_dir = tmp_path / "proj"
        project_yaml = _write_project_base_dir(
            base_dir, _download_config("https://example.com/lib.git", "v1.2.3", "remote_lib")
        )
        # A secret-bearing .env must never travel in the package.
        (base_dir / ".env").write_text("MY_SECRET=super-secret-value", encoding="utf-8")

        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        assert isinstance(result, ExportProjectResultSuccess)
        assert destination.exists()
        assert result.referenced_libraries == ["remote_lib"]
        assert result.copied_libraries == []
        # KEY NAMES only: the core secrets are present, but no values travel.
        assert "GT_CLOUD_API_KEY" in result.required_secret_keys
        assert "HF_TOKEN" in result.required_secret_keys

        with zipfile.ZipFile(destination) as archive:
            members = set(archive.namelist())
            assert PROJECT_TEMPLATE_FILENAME in members
            assert ADJACENT_CONFIG_FILENAME in members
            assert MANIFEST_FILENAME in members
            assert "inputs/asset.txt" in members
            # .env and the hidden caches must be excluded.
            assert ".env" not in members
            assert not any(name.startswith(".griptape-nodes-") for name in members)
            # Referenced (download) libs ship no source.
            assert not any(name.startswith("libraries/") for name in members)
            # No secret VALUE leaks into the archive bytes.
            archive_bytes = b"".join(archive.read(name) for name in members if not name.endswith("/"))
            assert b"super-secret-value" not in archive_bytes

    @pytest.mark.asyncio
    async def test_export_prunes_downloaded_library_sink_inside_base_dir(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A download lib cloned into libraries/ inside the base dir ships no source.

        The engine clones libraries_to_download into the project's
        libraries_directory (default 'libraries'), which sits inside the base
        dir. The plain mirror would bundle that referenced source; the export
        must prune it while keeping unrelated assets.
        """
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        base_dir = tmp_path / "proj"
        project_yaml = _write_project_base_dir(base_dir, _download_config("owner/remote_lib", "v1.0.0", "remote_lib"))
        # Simulate the engine having cloned the referenced lib into the sink.
        sink = base_dir / "libraries" / "remote_lib"
        sink.mkdir(parents=True)
        (sink / "griptape_nodes_library.json").write_text('{"name": "remote_lib"}', encoding="utf-8")
        (sink / "big_model.bin").write_text("DOWNLOADED-SOURCE-SHOULD-NOT-TRAVEL", encoding="utf-8")

        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        assert isinstance(result, ExportProjectResultSuccess)
        assert result.referenced_libraries == ["remote_lib"]
        assert result.copied_libraries == []

        with zipfile.ZipFile(destination) as archive:
            members = set(archive.namelist())
            # The downloaded sink subtree must be absent (referenced libs ship no source).
            assert not any(name.startswith("libraries/") for name in members)
            # Unrelated assets still travel.
            assert "inputs/asset.txt" in members
            archive_bytes = b"".join(archive.read(name) for name in members if not name.endswith("/"))
            assert b"DOWNLOADED-SOURCE-SHOULD-NOT-TRAVEL" not in archive_bytes

    @pytest.mark.asyncio
    async def test_export_nulls_parent_and_id_in_template(self, engine: Engine, tmp_path: Path) -> None:
        """The bundled YAML has parent links and id nulled, dirs still macro strings."""
        import zipfile

        from ruamel.yaml import YAML

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.publishing.project_packager import PROJECT_TEMPLATE_FILENAME

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )
        assert isinstance(result, ExportProjectResultSuccess)

        with zipfile.ZipFile(destination) as archive:
            bundled_yaml = archive.read(PROJECT_TEMPLATE_FILENAME).decode("utf-8")
        parsed = YAML().load(bundled_yaml)
        assert parsed.get("parent_project_path") is None
        assert parsed.get("parent_project_id") is None
        assert parsed.get("id") is None
        # Directory paths stay as macro strings so they re-resolve at import.
        assert parsed["directories"]["outputs"]["path_macro"] == "outputs"

    @pytest.mark.asyncio
    async def test_export_copies_local_library_and_rewrites_config(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A register-only local lib is true-copied and its config path is package-relative."""
        import json
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.settings import LIBRARIES_TO_REGISTER_KEY
        from griptape_nodes.retained_mode.publishing.project_packager import ADJACENT_CONFIG_FILENAME
        from griptape_nodes.utils.dict_utils import get_dot_value

        pm = engine.project_manager
        # The local library lives OUTSIDE the project base dir (absolute path), the
        # confirmed-real shape that must be copied and rewritten to be portable.
        lib_dir = tmp_path / "external_lib"
        lib_dir.mkdir()
        (lib_dir / "griptape_nodes_library.json").write_text('{"name": "external_lib"}', encoding="utf-8")
        # A secret-bearing .env inside the local library dir must not be true-copied
        # into the package: the copy path shares the base-dir mirror's exclusion set.
        (lib_dir / ".env").write_text("LIB_SECRET=copied-lib-secret-value", encoding="utf-8")
        register_path = str(lib_dir / "griptape_nodes_library.json")
        project_yaml = _write_project_base_dir(tmp_path / "proj", _register_config(register_path))
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )
        assert isinstance(result, ExportProjectResultSuccess)
        assert result.copied_libraries == [register_path]

        with zipfile.ZipFile(destination) as archive:
            members = set(archive.namelist())
            assert "libraries/external_lib/griptape_nodes_library.json" in members
            # The local library's .env (and its secret value) never travels.
            assert "libraries/external_lib/.env" not in members
            archive_bytes = b"".join(archive.read(name) for name in members if not name.endswith("/"))
            assert b"copied-lib-secret-value" not in archive_bytes
            bundled_config = json.loads(archive.read(ADJACENT_CONFIG_FILENAME))
        rewritten = get_dot_value(bundled_config, LIBRARIES_TO_REGISTER_KEY)
        assert rewritten == ["libraries/external_lib/griptape_nodes_library.json"]

    @pytest.mark.asyncio
    async def test_import_copied_local_library_resolves_against_new_base_dir(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A COPY_LOCAL lib is extracted and its rewritten config path resolves at the target.

        Closes the round-trip for the copied-library disposition: export rewrites
        the register path to a package-relative one, and import must extract that
        source under the new base dir AND leave the imported adjacent config
        pointing at the package-relative path so it resolves at the new location.
        """
        import json

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.settings import LIBRARIES_TO_REGISTER_KEY
        from griptape_nodes.utils.dict_utils import get_dot_value

        pm = engine.project_manager
        lib_dir = tmp_path / "external_lib"
        lib_dir.mkdir()
        (lib_dir / "griptape_nodes_library.json").write_text('{"name": "external_lib"}', encoding="utf-8")
        register_path = str(lib_dir / "griptape_nodes_library.json")
        project_yaml = _write_project_base_dir(tmp_path / "proj", _register_config(register_path))
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        target = tmp_path / "imported"
        result = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target)
        )
        assert isinstance(result, ImportProjectResultSuccess)

        # The copied source landed under the new base dir, and the imported config
        # points at the package-relative path so it resolves at the new location.
        package_relative = "libraries/external_lib/griptape_nodes_library.json"
        assert (target / package_relative).exists()
        imported_config = json.loads((target / "griptape_nodes_config.json").read_text(encoding="utf-8"))
        assert get_dot_value(imported_config, LIBRARIES_TO_REGISTER_KEY) == [package_relative]

    @pytest.mark.asyncio
    async def test_export_drops_self_referential_workspace_directory(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A workspace_directory equal to the project's own base dir is dropped on export.

        The source-machine absolute path would otherwise survive the round trip and
        make the importing engine re-download referenced libraries into the source
        workspace instead of the imported project's own libraries/ dir. Dropping it
        lets decide_workspace auto-default the workspace to the import target.
        """
        import json
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.publishing.project_packager import (
            ADJACENT_CONFIG_FILENAME,
            WORKSPACE_DIRECTORY_KEY,
        )

        pm = engine.project_manager
        base_dir = tmp_path / "proj"
        # workspace_directory points at the project's own base dir (self-contained).
        project_yaml = _write_project_base_dir(base_dir, {WORKSPACE_DIRECTORY_KEY: str(base_dir)})
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )
        assert isinstance(result, ExportProjectResultSuccess)

        with zipfile.ZipFile(destination) as archive:
            bundled_config = json.loads(archive.read(ADJACENT_CONFIG_FILENAME))
        assert WORKSPACE_DIRECTORY_KEY not in bundled_config

    @pytest.mark.asyncio
    async def test_export_preserves_external_workspace_directory(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A workspace_directory pointing outside the project's base dir is preserved.

        Such a value names a genuine external/shared workspace dependency we cannot
        relocate, so it must survive export verbatim rather than being silently dropped.
        """
        import json
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.publishing.project_packager import (
            ADJACENT_CONFIG_FILENAME,
            WORKSPACE_DIRECTORY_KEY,
        )

        pm = engine.project_manager
        base_dir = tmp_path / "proj"
        external_workspace = tmp_path / "shared_workspace"
        external_workspace.mkdir()
        project_yaml = _write_project_base_dir(base_dir, {WORKSPACE_DIRECTORY_KEY: str(external_workspace)})
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )
        assert isinstance(result, ExportProjectResultSuccess)

        with zipfile.ZipFile(destination) as archive:
            bundled_config = json.loads(archive.read(ADJACENT_CONFIG_FILENAME))
        assert bundled_config.get(WORKSPACE_DIRECTORY_KEY) == str(external_workspace)

    @pytest.mark.asyncio
    async def test_export_same_basename_copied_libraries_stay_distinct(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """Two COPY_LOCAL libs whose containing dirs share a basename keep distinct paths.

        The collision-suffix dirname (shared_lib, shared_lib_2) must flow through to
        BOTH the rewritten config and the manifest's per-lib source_relative_path. A
        basename-keyed manifest lookup would collapse the two onto one path and
        mislabel one lib's provenance; this locks the positional pairing in place.
        """
        import json
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.settings import LIBRARIES_TO_REGISTER_KEY
        from griptape_nodes.retained_mode.publishing.project_packager import (
            ADJACENT_CONFIG_FILENAME,
            MANIFEST_FILENAME,
        )
        from griptape_nodes.utils.dict_utils import get_dot_value

        pm = engine.project_manager
        # Two libraries in same-basename containing dirs under different parents.
        lib_dir_a = tmp_path / "a" / "shared_lib"
        lib_dir_b = tmp_path / "b" / "shared_lib"
        lib_dir_a.mkdir(parents=True)
        lib_dir_b.mkdir(parents=True)
        (lib_dir_a / "griptape_nodes_library.json").write_text('{"name": "lib_a"}', encoding="utf-8")
        (lib_dir_b / "griptape_nodes_library.json").write_text('{"name": "lib_b"}', encoding="utf-8")
        register_path_a = str(lib_dir_a / "griptape_nodes_library.json")
        register_path_b = str(lib_dir_b / "griptape_nodes_library.json")
        config = {
            "app_events": {
                "on_app_initialization_complete": {
                    "libraries_to_download": [],
                    "libraries_to_register": [register_path_a, register_path_b],
                }
            }
        }
        project_yaml = _write_project_base_dir(tmp_path / "proj", config)
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        result = pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )
        assert isinstance(result, ExportProjectResultSuccess)

        with zipfile.ZipFile(destination) as archive:
            members = set(archive.namelist())
            bundled_config = json.loads(archive.read(ADJACENT_CONFIG_FILENAME))
            manifest = json.loads(archive.read(MANIFEST_FILENAME))

        # Both sources are copied under distinct, collision-suffixed dirs.
        assert "libraries/shared_lib/griptape_nodes_library.json" in members
        assert "libraries/shared_lib_2/griptape_nodes_library.json" in members

        # The rewritten config preserves order and gives each entry its own path.
        rewritten = get_dot_value(bundled_config, LIBRARIES_TO_REGISTER_KEY)
        assert rewritten == [
            "libraries/shared_lib/griptape_nodes_library.json",
            "libraries/shared_lib_2/griptape_nodes_library.json",
        ]

        # The manifest records a distinct source_relative_path per copied lib; a
        # basename-keyed lookup would have collapsed these to a single path.
        copied_paths = [
            lib["source_relative_path"] for lib in manifest["libraries"] if lib["disposition"] == "COPY_LOCAL"
        ]
        assert copied_paths == [
            "libraries/shared_lib/griptape_nodes_library.json",
            "libraries/shared_lib_2/griptape_nodes_library.json",
        ]


class TestPreviewImportProject:
    """Test on_preview_import_project_request reads a manifest without extracting."""

    def test_preview_missing_archive_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Previewing a non-existent archive returns a Failure."""
        from griptape_nodes.retained_mode.events.project_events import (
            PreviewImportProjectRequest,
            PreviewImportProjectResultFailure,
        )

        pm = engine.project_manager
        result = pm.on_preview_import_project_request(
            PreviewImportProjectRequest(archive_path=tmp_path / "missing.zip")
        )
        assert isinstance(result, PreviewImportProjectResultFailure)

    def test_preview_non_zip_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Previewing a file that is not a zip returns a Failure."""
        from griptape_nodes.retained_mode.events.project_events import (
            PreviewImportProjectRequest,
            PreviewImportProjectResultFailure,
        )

        not_a_zip = tmp_path / "plain.zip"
        not_a_zip.write_text("this is not a zip archive", encoding="utf-8")

        pm = engine.project_manager
        result = pm.on_preview_import_project_request(PreviewImportProjectRequest(archive_path=not_a_zip))
        assert isinstance(result, PreviewImportProjectResultFailure)

    @pytest.mark.asyncio
    async def test_non_dict_manifest_fails_cleanly(self, engine: Engine, tmp_path: Path) -> None:
        """A valid-JSON-but-non-dict manifest returns a clean Failure, not a traceback.

        A tampered package whose manifest.json parses to a list/number/string would
        otherwise reach is_manifest_schema_compatible(...).get(...) and raise an
        uncaught AttributeError. read_manifest rejects the non-dict as a
        JSONDecodeError (already in the handlers' caught set) so both preview and
        import surface a Failure instead of crashing.
        """
        import zipfile

        from griptape_nodes.retained_mode.events.project_events import (
            ImportProjectRequest,
            ImportProjectResultFailure,
            PreviewImportProjectRequest,
            PreviewImportProjectResultFailure,
        )
        from griptape_nodes.retained_mode.publishing.project_packager import MANIFEST_FILENAME

        bad_manifest_zip = tmp_path / "bad-manifest.zip"
        with zipfile.ZipFile(bad_manifest_zip, "w") as archive:
            archive.writestr(MANIFEST_FILENAME, "[]")

        pm = engine.project_manager

        preview_result = pm.on_preview_import_project_request(
            PreviewImportProjectRequest(archive_path=bad_manifest_zip)
        )
        assert isinstance(preview_result, PreviewImportProjectResultFailure)

        import_result = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=bad_manifest_zip, target_directory=tmp_path / "imported")
        )
        assert isinstance(import_result, ImportProjectResultFailure)

    @pytest.mark.asyncio
    async def test_preview_valid_archive_returns_manifest_and_unset_secrets(
        self,
        engine: Engine,
        tmp_path: Path,
    ) -> None:
        """A valid package previews its manifest plus the unset required secret keys."""
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            PreviewImportProjectRequest,
            PreviewImportProjectResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        result = pm.on_preview_import_project_request(PreviewImportProjectRequest(archive_path=destination))

        assert isinstance(result, PreviewImportProjectResultSuccess)
        assert result.manifest["manifest_schema_version"].startswith("1.")
        # The manifest carries the required secret KEY names; unset_secret_keys is
        # the subset with no value in this environment (which may or may not have
        # the core secrets set, so assert the relationship rather than membership).
        required = result.manifest["required_secret_keys"]
        assert "GT_CLOUD_API_KEY" in required
        assert "HF_TOKEN" in required
        assert set(result.unset_secret_keys) <= set(required)


class TestImportProject:
    """Test on_import_project_request extracts a package and registers the project."""

    @pytest.mark.asyncio
    async def test_import_registers_new_project_with_assets(self, engine: Engine, tmp_path: Path) -> None:
        """Importing into a fresh dir registers the project and activates it; macros follow the active workspace."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            GetPathForMacroRequest,
            GetPathForMacroResultSuccess,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        target = tmp_path / "imported"
        result = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target, set_as_current=True)
        )

        assert isinstance(result, ImportProjectResultSuccess)
        assert result.project_id in pm._successfully_loaded_project_templates
        # The asset extracted under the new base dir, and the base dir re-points there.
        assert (target / "inputs" / "asset.txt").read_text(encoding="utf-8") == "asset-contents"
        imported_info = pm._successfully_loaded_project_templates[result.project_id]
        assert imported_info.project_base_dir.resolve() == target.resolve()

        # set_as_current took effect: the imported project is the active one.
        assert pm._current_project_id == result.project_id

        # {outputs} resolves against the active project's workspace, proving the
        # macro layer follows the import rather than pointing back at the source
        # dir. A standalone import with no workspace_directory of its own adopts
        # the global configured workspace (decide_workspace branch 5), so the
        # macro anchors there rather than under the export source.
        active_workspace = pm._config_manager.workspace_path
        macro_result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/result.txt"), variables={})
        )
        assert isinstance(macro_result, GetPathForMacroResultSuccess)
        assert macro_result.absolute_path.resolve() == (active_workspace / "outputs" / "result.txt").resolve()
        source_dir = (tmp_path / "proj").resolve()
        assert source_dir not in macro_result.absolute_path.resolve().parents

    @pytest.mark.asyncio
    async def test_import_with_new_name_renames_template(self, engine: Engine, tmp_path: Path) -> None:
        """A new_project_name renames the imported template (duplicate/branch)."""
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        target = tmp_path / "branch"
        result = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target, new_project_name="Branch X")
        )

        assert isinstance(result, ImportProjectResultSuccess)
        imported_info = pm._successfully_loaded_project_templates[result.project_id]
        assert imported_info.template.name == "Branch X"

    @pytest.mark.asyncio
    async def test_import_two_targets_are_distinct_projects(self, engine: Engine, tmp_path: Path) -> None:
        """Importing the same package to two dirs yields two distinct registrations."""
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        first = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=tmp_path / "a")
        )
        second = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=tmp_path / "b")
        )

        assert isinstance(first, ImportProjectResultSuccess)
        assert isinstance(second, ImportProjectResultSuccess)
        assert first.project_id != second.project_id

    @pytest.mark.asyncio
    async def test_import_same_dir_without_overwrite_fails(self, engine: Engine, tmp_path: Path) -> None:
        """Re-importing into a dir that already has a project file fails unless overwrite."""
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ImportProjectRequest,
            ImportProjectResultFailure,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        target = tmp_path / "imported"
        first = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target)
        )
        assert isinstance(first, ImportProjectResultSuccess)

        second = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target)
        )
        assert isinstance(second, ImportProjectResultFailure)

    @pytest.mark.asyncio
    async def test_import_unset_secret_reported_no_value_written(
        self,
        engine: Engine,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A required secret with no value in the target env is reported, never written.

        Uses a synthetic secret key guaranteed absent from the environment so the
        assertion does not depend on whether the dev machine has the core secrets
        set. The export reads required keys from secrets_to_register, so injecting
        the synthetic key there makes it travel in the manifest.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        synthetic_key = "GTN_PACKAGING_TEST_UNSET_SECRET"
        monkeypatch.delenv(synthetic_key, raising=False)

        pm = engine.project_manager
        secrets_manager = engine.secrets_manager
        monkeypatch.setattr(
            type(secrets_manager),
            "secrets_to_register",
            property(lambda _self: {synthetic_key: ""}),
        )

        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        destination = tmp_path / "out.zip"
        pm.on_export_project_request(
            ExportProjectRequest(project_id=load_result.project_id, destination_path=destination)
        )

        target = tmp_path / "imported"
        result = await pm.on_import_project_request(
            ImportProjectRequest(archive_path=destination, target_directory=target)
        )

        assert isinstance(result, ImportProjectResultSuccess)
        assert result.required_secret_keys == [synthetic_key]
        assert synthetic_key in result.unset_secret_keys
        # Detection must not have created/written the secret value.
        assert secrets_manager.get_secret(synthetic_key, should_error_on_not_found=False) is None

    @pytest.mark.asyncio
    async def test_round_trip_with_string_paths_from_wire(self, engine: Engine, tmp_path: Path) -> None:
        """Path-typed request fields arriving as wire strings round-trip cleanly.

        project_events declares destination_path/archive_path/target_directory as
        Path. Over the WebSocket they arrive as plain JSON strings, and cattrs
        coerces them to Path for every request here -- including
        ExportProjectRequest, whose project_id: ProjectID annotation used to be a
        TYPE_CHECKING-only forward reference that made get_type_hints() raise for
        the whole class and dropped it to a no-coercion structure. ProjectID now
        lives in project_events at runtime (pydantic consumers need the name
        resolvable too), so the exception is gone. The handler still coerces at
        the boundary, which keeps it safe for any payload that arrives unconverted.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            ExportProjectRequest,
            ExportProjectResultSuccess,
            ImportProjectRequest,
            ImportProjectResultSuccess,
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
            PreviewImportProjectRequest,
            PreviewImportProjectResultSuccess,
        )

        converter = converters.engine

        pm = engine.project_manager
        project_yaml = _write_project_base_dir(tmp_path / "proj")
        load_result = await pm.on_load_project_template_request(LoadProjectTemplateRequest(project_path=project_yaml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)

        destination = tmp_path / "out.zip"
        export_request = converter.structure(
            {"project_id": load_result.project_id, "destination_path": str(destination)},
            ExportProjectRequest,
        )
        # ProjectID resolves at runtime now, so this class coerces like the others.
        assert isinstance(export_request.destination_path, Path)
        export_result = pm.on_export_project_request(export_request)
        assert isinstance(export_result, ExportProjectResultSuccess)

        preview_request = converter.structure({"archive_path": str(destination)}, PreviewImportProjectRequest)
        assert isinstance(preview_request.archive_path, Path)
        preview_result = pm.on_preview_import_project_request(preview_request)
        assert isinstance(preview_result, PreviewImportProjectResultSuccess)

        target = tmp_path / "imported"
        import_request = converter.structure(
            {"archive_path": str(destination), "target_directory": str(target)},
            ImportProjectRequest,
        )
        assert isinstance(import_request.archive_path, Path)
        assert isinstance(import_request.target_directory, Path)
        import_result = await pm.on_import_project_request(import_request)
        assert isinstance(import_result, ImportProjectResultSuccess)
        assert import_result.project_id in pm._successfully_loaded_project_templates


class TestProjectManagerGetProjectChain:
    """`get_project_chain` resolves a project and its ancestors, leaf-first."""

    @staticmethod
    def _pm() -> ProjectManager:
        return ProjectManager(Mock(), Mock(), Mock())

    @staticmethod
    def _register(
        pm: ProjectManager,
        project_id: str,
        *,
        name: str | None = None,
        parent_id: str | None = None,
        file: Path | None = None,
    ) -> None:
        """Register an id-linked project directly in the in-memory registry.

        The parent link is an explicit `parent_project_id`, so the walk resolves it
        through the registry without touching disk; `name` rides on the template so
        each chain entry can assert a distinct display name.
        """
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.default_project_template import DEFAULT_PROJECT_TEMPLATE
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        update: dict[str, Any] = {"id": project_id, "parent_project_id": parent_id}
        if name is not None:
            update["name"] = name
        template = DEFAULT_PROJECT_TEMPLATE.model_copy(update=update)
        pm._successfully_loaded_project_templates[project_id] = ProjectInfo(
            project_id=project_id,
            project_file_path=file,
            project_base_dir=file.parent if file is not None else Path("/"),
            template=template,
            validation=ProjectValidationInfo(status=ProjectValidationStatus.GOOD),
            parsed_situation_schemas={},
            parsed_directory_schemas={},
        )

    def test_chain_for_parentless_project_is_just_itself(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        self._register(pm, "solo", name="Solo")
        pm._current_project_id = "solo"
        assert pm.get_project_chain() == [ProjectChainEntry(id="solo", name="Solo")]

    def test_chain_walks_parents_leaf_first(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        self._register(pm, "root", name="Root")
        self._register(pm, "mid", name="Mid", parent_id="root")
        self._register(pm, "leaf", name="Leaf", parent_id="mid")
        pm._current_project_id = "leaf"
        assert pm.get_project_chain() == [
            ProjectChainEntry(id="leaf", name="Leaf"),
            ProjectChainEntry(id="mid", name="Mid"),
            ProjectChainEntry(id="root", name="Root"),
        ]

    def test_chain_accepts_explicit_project_id_overriding_current(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        self._register(pm, "root", name="Root")
        self._register(pm, "leaf", name="Leaf", parent_id="root")
        pm._current_project_id = "root"
        assert pm.get_project_chain("leaf") == [
            ProjectChainEntry(id="leaf", name="Leaf"),
            ProjectChainEntry(id="root", name="Root"),
        ]

    def test_chain_breaks_on_cycle_without_repeating(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        # a -> b -> a: the walk must terminate at the first repeated id.
        self._register(pm, "a", name="A", parent_id="b")
        self._register(pm, "b", name="B", parent_id="a")
        pm._current_project_id = "a"
        assert pm.get_project_chain() == [
            ProjectChainEntry(id="a", name="A"),
            ProjectChainEntry(id="b", name="B"),
        ]

    def test_chain_surfaces_unregistered_parent_by_id_then_stops(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        self._register(pm, "leaf", name="Leaf", parent_id="ghost")
        pm._current_project_id = "leaf"
        # The unregistered parent's id is surfaced (so a policy can still match it),
        # but it has no template to walk further and no resolved name.
        assert pm.get_project_chain() == [
            ProjectChainEntry(id="leaf", name="Leaf"),
            ProjectChainEntry(id="ghost", name=None),
        ]

    def test_chain_for_unregistered_start_is_just_its_id(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import ProjectChainEntry

        pm = self._pm()
        pm._current_project_id = "missing"
        assert pm.get_project_chain() == [ProjectChainEntry(id="missing", name=None)]

    def test_chain_defaults_to_current_project(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        pm = self._pm()
        # __init__ registers system defaults and points the current id at them.
        chain = pm.get_project_chain()
        assert [entry.id for entry in chain] == [SYSTEM_DEFAULTS_KEY]


class TestHypotheticalMacroResolution:
    """project_id on macro requests: 'how WOULD this macro resolve if I were on project Y?'."""

    @staticmethod
    def _pm_with_two_projects() -> ProjectManager:
        """Build a ProjectManager with a current project X and a loaded-but-not-current project Y.

        Both define an {outputs} directory anchored at {project_dir}, so the same macro
        resolves to different paths depending on which project context is selected.
        """
        from griptape_nodes.common.project_templates import (
            DirectoryDefinition,
            ProjectTemplate,
            ProjectValidationInfo,
            ProjectValidationStatus,
        )
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        mock_config = Mock()
        mock_config.workspace_path = Path("/workspace")
        mock_config.get_config_value.return_value = "staticfiles"
        pm = ProjectManager(Mock(), mock_config, Mock())

        from griptape_nodes.common.project_templates.situation import (
            SituationFilePolicy,
            SituationPolicy,
            SituationTemplate,
        )

        for project_name, base_dir in (("project_x", Path("/projects/x")), ("project_y", Path("/projects/y"))):
            template = ProjectTemplate(
                project_template_schema_version="0.1.0",
                name=project_name,
                directories={
                    "outputs": DirectoryDefinition(name="outputs", path_macro="{project_dir}/outputs"),
                },
                situations={
                    "save_output": SituationTemplate(
                        name="save_output",
                        macro=f"{{outputs}}/{project_name}_{{file_name}}",
                        policy=SituationPolicy(on_collision=SituationFilePolicy.OVERWRITE, create_dirs=True),
                    ),
                },
                environment={},
            )
            validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
            project_id = str(base_dir / "project.yml")
            pm._successfully_loaded_project_templates[project_id] = ProjectInfo(
                project_id=project_id,
                project_file_path=base_dir / "project.yml",
                project_base_dir=base_dir,
                template=template,
                validation=validation,
                parsed_situation_schemas=pm._parse_situation_macros(template.situations, validation),
                parsed_directory_schemas=pm._parse_directory_macros(template.directories, validation),
            )

        pm._current_project_id = str(Path("/projects/x") / "project.yml")
        return pm

    def test_path_resolves_against_hypothetical_project(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={}, project_id=project_y)
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/projects/y/outputs/img.png")

    def test_path_project_id_none_uses_current(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={})
        )
        assert isinstance(result, GetPathForMacroResultSuccess)
        assert result.resolved_path == Path("/projects/x/outputs/img.png")

    def test_path_unknown_project_id_fails_cleanly(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        result = pm.on_get_path_for_macro_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/img.png"), variables={}, project_id="not_loaded")
        )
        assert isinstance(result, GetPathForMacroResultFailure)
        assert "not_loaded" in str(result.result_details)

    def test_state_analysis_against_hypothetical_project(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_get_state_for_macro_request(
            GetStateForMacroRequest(
                parsed_macro=ParsedMacro("{outputs}/{file_name}"), variables={}, project_id=project_y
            )
        )
        assert isinstance(result, GetStateForMacroResultSuccess)
        assert "outputs" in result.satisfied_variables
        assert "file_name" in result.missing_required_variables
        assert not result.can_resolve

    def test_state_analysis_unknown_project_id_fails_cleanly(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        result = pm.on_get_state_for_macro_request(
            GetStateForMacroRequest(parsed_macro=ParsedMacro("{outputs}"), variables={}, project_id="not_loaded")
        )
        assert isinstance(result, GetStateForMacroResultFailure)

    def test_match_auto_resolve_builtins_against_hypothetical_project(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_match_path_against_macro_request(
            AttemptMatchPathAgainstMacroRequest(
                parsed_macro=ParsedMacro("{project_dir}/{file_name}"),
                file_path="/projects/y/render.exr",
                known_variables={},
                auto_resolve_builtins=True,
                project_id=project_y,
            )
        )
        assert isinstance(result, AttemptMatchPathAgainstMacroResultSuccess)
        assert result.match_failure is None
        assert result.extracted_variables is not None
        assert result.extracted_variables["file_name"] == "render.exr"

    def test_match_auto_resolve_unknown_project_id_fails(self) -> None:
        from griptape_nodes.common.macro_parser import ParsedMacro

        pm = self._pm_with_two_projects()
        result = pm.on_match_path_against_macro_request(
            AttemptMatchPathAgainstMacroRequest(
                parsed_macro=ParsedMacro("{project_dir}/{file_name}"),
                file_path="/projects/y/render.exr",
                known_variables={},
                auto_resolve_builtins=True,
                project_id="not_loaded",
            )
        )
        assert isinstance(result, AttemptMatchPathAgainstMacroResultFailure)

    def test_stored_project_variable_fills_macro(self, engine: Engine) -> None:
        """A stored project variable participates in path resolution (below caller, above env)."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.variable_types import FlowVariable, VariableLayer

        pm = self._pm_with_two_projects()
        project_x = str(Path("/projects/x") / "project.yml")
        variables_manager = engine.variables_manager
        stored_layer = VariableLayer()
        stored_layer.set(FlowVariable(name="shot_code", owning_flow_name=None, type="str", value="sc042"))
        variables_manager.set_project_variables(project_x, stored_layer)
        try:
            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{shot_code}/img.png"), variables={})
            )
            assert isinstance(result, GetPathForMacroResultSuccess)
            assert result.resolved_path == Path("/projects/x/outputs/sc042/img.png")
        finally:
            variables_manager.remove_project_variables(project_x)

    def test_caller_supplied_value_beats_stored_project_variable(self, engine: Engine) -> None:
        """Precedence: caller-supplied > stored project variable."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.variable_types import FlowVariable, VariableLayer

        pm = self._pm_with_two_projects()
        project_x = str(Path("/projects/x") / "project.yml")
        variables_manager = engine.variables_manager
        stored_layer = VariableLayer()
        stored_layer.set(FlowVariable(name="shot_code", owning_flow_name=None, type="str", value="sc042"))
        variables_manager.set_project_variables(project_x, stored_layer)
        try:
            result = pm.on_get_path_for_macro_request(
                GetPathForMacroRequest(
                    parsed_macro=ParsedMacro("{outputs}/{shot_code}/img.png"),
                    variables={"shot_code": "sc999"},
                )
            )
            assert isinstance(result, GetPathForMacroResultSuccess)
            assert result.resolved_path == Path("/projects/x/outputs/sc999/img.png")
        finally:
            variables_manager.remove_project_variables(project_x)

    def test_get_situation_against_hypothetical_project(self) -> None:
        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_get_situation_request(GetSituationRequest(situation_name="save_output", project_id=project_y))
        assert isinstance(result, GetSituationResultSuccess)
        # Each project's situation macro embeds its own name — proves the selected
        # project's template answered, not the current one.
        assert "project_y" in result.situation.macro

    def test_get_situation_project_id_none_uses_current(self) -> None:
        pm = self._pm_with_two_projects()
        result = pm.on_get_situation_request(GetSituationRequest(situation_name="save_output"))
        assert isinstance(result, GetSituationResultSuccess)
        assert "project_x" in result.situation.macro

    def test_get_situation_unknown_project_id_fails_cleanly(self) -> None:
        pm = self._pm_with_two_projects()
        result = pm.on_get_situation_request(GetSituationRequest(situation_name="save_output", project_id="not_loaded"))
        assert isinstance(result, GetSituationResultFailure)
        assert "not_loaded" in str(result.result_details)

    def test_get_all_situations_against_hypothetical_project(self) -> None:
        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_get_all_situations_for_project_request(GetAllSituationsForProjectRequest(project_id=project_y))
        assert isinstance(result, GetAllSituationsForProjectResultSuccess)
        assert "project_y" in result.situations["save_output"]

    def test_get_all_situations_unknown_project_id_fails_cleanly(self) -> None:
        pm = self._pm_with_two_projects()
        result = pm.on_get_all_situations_for_project_request(
            GetAllSituationsForProjectRequest(project_id="not_loaded")
        )
        assert isinstance(result, GetAllSituationsForProjectResultFailure)

    def test_map_absolute_path_against_hypothetical_project(self) -> None:
        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_attempt_map_absolute_path_to_project_request(
            AttemptMapAbsolutePathToProjectRequest(
                absolute_path=Path("/projects/y/outputs/render.exr"), project_id=project_y
            )
        )
        assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
        assert result.mapped_path == "{outputs}/render.exr"

    def test_map_absolute_path_outside_hypothetical_project_returns_none(self) -> None:
        """A path inside CURRENT project X is outside hypothetical project Y — mapped_path None."""
        pm = self._pm_with_two_projects()
        project_y = str(Path("/projects/y") / "project.yml")
        result = pm.on_attempt_map_absolute_path_to_project_request(
            AttemptMapAbsolutePathToProjectRequest(
                absolute_path=Path("/projects/x/outputs/render.exr"), project_id=project_y
            )
        )
        assert isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess)
        assert result.mapped_path is None

    def test_state_analysis_counts_stored_project_variable_satisfied(self, engine: Engine) -> None:
        """State analysis agrees with path resolution about stored project variables."""
        from griptape_nodes.common.macro_parser import ParsedMacro
        from griptape_nodes.retained_mode.variable_types import FlowVariable, VariableLayer

        pm = self._pm_with_two_projects()
        project_x = str(Path("/projects/x") / "project.yml")
        variables_manager = engine.variables_manager
        stored_layer = VariableLayer()
        stored_layer.set(FlowVariable(name="shot_code", owning_flow_name=None, type="str", value="sc042"))
        variables_manager.set_project_variables(project_x, stored_layer)
        try:
            result = pm.on_get_state_for_macro_request(
                GetStateForMacroRequest(parsed_macro=ParsedMacro("{outputs}/{shot_code}"), variables={})
            )
            assert isinstance(result, GetStateForMacroResultSuccess)
            assert "shot_code" in result.satisfied_variables
            assert result.can_resolve
        finally:
            variables_manager.remove_project_variables(project_x)


class TestProjectVariableResolution:
    """ProjectManager's computed-variable surface: resolve_project_variable + project_computed_names."""

    @staticmethod
    def _pm() -> ProjectManager:
        return ProjectManager(Mock(), Mock(), Mock())

    def test_computed_names_include_builtins_for_current_project(self) -> None:
        pm = self._pm()
        names = pm.project_computed_names(project_id=None)
        assert "workspace_dir" in names
        assert "project_dir" in names
        assert "workflow_dir" in names

    def test_computed_names_unknown_project_is_empty(self) -> None:
        pm = self._pm()
        assert pm.project_computed_names(project_id="not_loaded") == set()

    def test_resolve_project_id_none_maps_to_current(self) -> None:
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        pm = self._pm()
        assert pm.resolve_project_id(None) == SYSTEM_DEFAULTS_KEY
        assert pm.resolve_project_id("not_loaded") is None

    def test_resolve_builtin_returns_plain_snapshot(self) -> None:
        from griptape_nodes.retained_mode.variable_types import FlowVariable, VariablePermission

        pm = self._pm()
        synthetic_ws = Path("/synthetic/ws")
        pm._config_manager.workspace_path = synthetic_ws
        variable = pm.resolve_project_variable("workspace_dir", project_id=None, workflow=None)
        assert type(variable) is FlowVariable
        # Production stringifies the Path, so compare via str(Path) — on Windows the
        # separators come back as backslashes.
        assert variable.value == str(synthetic_ws)
        assert variable.permission is VariablePermission.READ_ONLY

    def test_resolve_unknown_name_raises_value_error(self) -> None:
        pm = self._pm()
        with pytest.raises(ValueError, match="Unknown computed project variable"):
            pm.resolve_project_variable("not_defined_anywhere", project_id=None, workflow=None)

    def test_resolve_unknown_project_raises_value_error(self) -> None:
        pm = self._pm()
        with pytest.raises(ValueError, match="not loaded"):
            pm.resolve_project_variable("workspace_dir", project_id="not_loaded", workflow=None)

    def test_resolve_context_not_ready_propagates(self) -> None:
        """A builtin whose live context isn't ready raises for the caller to handle."""
        pm = self._pm()

        def blow_up(name: str, project_info: object, workflow: object) -> str:  # noqa: ARG001
            msg = "context not ready"
            raise RuntimeError(msg)

        with (
            patch.object(pm, "_get_builtin_variable_value", side_effect=blow_up),
            pytest.raises(RuntimeError, match="context not ready"),
        ):
            pm.resolve_project_variable("workflow_dir", project_id=None, workflow=None)

    def test_resolved_snapshot_serializes_cleanly(self) -> None:
        """Regression: the snapshot must survive cattrs unstructure (no live resolver attached)."""
        converter = converters.engine

        pm = self._pm()
        synthetic_ws = Path("/synthetic/ws")
        pm._config_manager.workspace_path = synthetic_ws
        variable = pm.resolve_project_variable("workspace_dir", project_id=None, workflow=None)
        serialized = converter.unstructure(variable)
        assert serialized["name"] == "workspace_dir"
        # Compare via str(Path): Windows stringifies with backslash separators.
        assert serialized["value"] == str(synthetic_ws)


class TestWritableProjectVariables:
    """#5142: project.yml `variables:` — schema, load-install, merge, write-through, persistence."""

    # The int-typed test variable's value, shared by the YAML fixture and assertions.
    FRAME_START = 1001

    @pytest.fixture(autouse=True)
    def _flow_context(self, engine: Engine) -> Any:
        """Bootstrap a workflow + flow: variable requests resolve a starting flow before scope logic."""
        from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
        from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest

        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        engine.context_manager.push_workflow("p4_test_wf")
        result = engine.handle_request(
            CreateFlowRequest(parent_flow_name=None, flow_name="p4_test_flow", set_as_new_context=True)
        )
        assert isinstance(result, CreateFlowResultSuccess)
        yield
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    VARIABLES_YAML = """
variables:
  shot_code:
    value: sc042
  frame_start:
    value: 1001
    type: int
  facility:
    value: mtl
    permission: read_only
"""

    @staticmethod
    def _write_and_load(engine: Engine, tmp_path: Path, extra_yaml: str) -> str:
        """Write a minimal project.yml with the given extra section, load it, return project_id."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_yml = tmp_path / "project_template.yml"
        base_yaml = DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE)
        project_yml.write_text(base_yaml + extra_yaml)
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        return load_result.project_id

    @staticmethod
    def _unload(engine: Engine, project_id: str) -> None:
        from griptape_nodes.retained_mode.events.project_events import UnregisterProjectTemplateRequest

        engine.handle_request(UnregisterProjectTemplateRequest(project_id=project_id))

    def test_schema_parses_value_type_permission(self) -> None:
        from griptape_nodes.common.project_templates import ProjectVariableDef
        from griptape_nodes.retained_mode.variable_types import VariablePermission

        var = ProjectVariableDef(
            name="frame_start", value=self.FRAME_START, type="int", permission=VariablePermission.READ_ONLY
        )
        assert var.value == self.FRAME_START
        assert var.type == "int"
        assert var.permission is VariablePermission.READ_ONLY
        # Defaults: type str, permission read_write.
        var2 = ProjectVariableDef(name="shot", value="sc042")
        assert var2.type == "str"
        assert var2.permission is VariablePermission.READ_WRITE

    def test_schema_rejects_bool_and_type_mismatch(self) -> None:
        from pydantic import ValidationError

        from griptape_nodes.common.project_templates import ProjectVariableDef

        # Strict value types: a YAML bool is neither a StrictStr nor a StrictInt
        # (bool is excluded from strict int), so it fails both union branches.
        with pytest.raises(ValidationError):
            ProjectVariableDef(name="flag", value=True)
        with pytest.raises(ValidationError, match="declares type 'int'"):
            ProjectVariableDef(name="shot", value="sc042", type="int")

    def test_load_installs_stored_layer(self, engine: Engine, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.variable_types import VariablePermission

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            variables_manager = engine.variables_manager
            values = variables_manager.stored_project_variable_values(project_id)
            assert values == {"shot_code": "sc042", "frame_start": self.FRAME_START, "facility": "mtl"}
            stored = {v.name: v for v in variables_manager.stored_project_variables(project_id)}
            assert stored["frame_start"].type == "int"
            assert stored["facility"].permission is VariablePermission.READ_ONLY
            assert stored["shot_code"].permission is VariablePermission.READ_WRITE
        finally:
            self._unload(engine, project_id)

    def test_unload_removes_stored_layer(self, engine: Engine, tmp_path: Path) -> None:

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        self._unload(engine, project_id)
        assert engine.variables_manager.stored_project_variable_values(project_id) == {}

    def test_collision_with_computed_name_warns_and_is_shadowed(self, engine: Engine, tmp_path: Path) -> None:
        """A variable named like a builtin loads with a warning; resolution returns the builtin."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_yml = tmp_path / "project_template.yml"
        base_yaml = DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE)
        project_yml.write_text(base_yaml + "\nvariables:\n  workspace_dir:\n    value: /hijack\n")
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        try:
            warnings = [p for p in load_result.validation.problems if "workspace_dir" in p.message]
            assert warnings, "expected a collision warning for workspace_dir"
            # Resolution: computed wins — the stored /hijack value is unreachable.
            pm = engine.project_manager
            resolved = pm.resolve_project_variable("workspace_dir", project_id=load_result.project_id, workflow=None)
            assert resolved.value != "/hijack"
        finally:
            self._unload(engine, load_result.project_id)

    def test_parent_child_merge_overlay_and_tombstone(self) -> None:
        """Child overlay: replaces one entry, tombstones another, inherits the rest."""
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
            load_partial_project_template,
        )
        from griptape_nodes.common.project_templates.project import ProjectTemplate

        base_yaml = f"""
project_template_schema_version: "{DEFAULT_PROJECT_TEMPLATE.project_template_schema_version}"
name: parent
variables:
  shot_code:
    value: sc042
  facility:
    value: mtl
  frame_start:
    value: 1001
    type: int
"""
        child_yaml = f"""
project_template_schema_version: "{DEFAULT_PROJECT_TEMPLATE.project_template_schema_version}"
name: child
variables:
  shot_code:
    value: sc099
  facility: null
"""
        base_validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        base_overlay = load_partial_project_template(base_yaml, base_validation)
        assert base_overlay is not None
        base = ProjectTemplate.merge(DEFAULT_PROJECT_TEMPLATE, base_overlay, base_validation)

        child_validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        child_overlay = load_partial_project_template(child_yaml, child_validation)
        assert child_overlay is not None
        merged = ProjectTemplate.merge(base, child_overlay, child_validation)

        assert merged.variables["shot_code"].value == "sc099"  # overridden
        assert "facility" not in merged.variables  # tombstoned
        assert merged.variables["frame_start"].value == self.FRAME_START  # inherited

    def test_merge_invalid_entry_is_validation_error_not_crash(self) -> None:
        from griptape_nodes.common.project_templates import (
            ProjectValidationInfo,
            ProjectValidationStatus,
            load_partial_project_template,
        )
        from griptape_nodes.common.project_templates.project import ProjectTemplate

        bad_yaml = f"""
project_template_schema_version: "{DEFAULT_PROJECT_TEMPLATE.project_template_schema_version}"
name: bad
variables:
  flag:
    value: true
"""
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        overlay = load_partial_project_template(bad_yaml, validation)
        assert overlay is not None
        merged = ProjectTemplate.merge(DEFAULT_PROJECT_TEMPLATE, overlay, validation)
        assert "flag" not in merged.variables
        assert any("flag" in p.field_path for p in validation.problems)

    def test_set_value_writes_through_and_persists(self, engine: Engine, tmp_path: Path) -> None:
        """SetVariableValue on a READ_WRITE project variable mutates the layer AND the file."""
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableValueRequest,
            SetVariableValueResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                SetVariableValueRequest(
                    name="shot_code",
                    value="sc777",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariableValueResultSuccess)
            # Layer updated:
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["shot_code"] == "sc777"
            # File updated (eager persistence):
            assert "sc777" in (tmp_path / "project_template.yml").read_text()
        finally:
            self._unload(engine, project_id)

    def test_read_only_project_variable_refuses_write(self, engine: Engine, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableValueRequest,
            SetVariableValueResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                SetVariableValueRequest(
                    name="facility",
                    value="nyc",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariableValueResultFailure)
            assert "read-only" in str(result.result_details)
            # Unchanged in the layer:
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["facility"] == "mtl"
        finally:
            self._unload(engine, project_id)

    def test_persisted_write_survives_reload(self, engine: Engine, tmp_path: Path) -> None:
        """Write → unload → reload from disk: the new value comes back."""
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableValueRequest,
            SetVariableValueResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        result = engine.handle_request(
            SetVariableValueRequest(
                name="shot_code", value="sc777", lookup_scope=VariableScope.PROJECT_ONLY, project_id=project_id
            )
        )
        assert isinstance(result, SetVariableValueResultSuccess)
        self._unload(engine, project_id)

        reloaded_id = self._write_and_load_existing(engine, tmp_path)
        try:
            values = engine.variables_manager.stored_project_variable_values(reloaded_id)
            assert values["shot_code"] == "sc777"
            # Untouched entries also survive the persist→reload round-trip.
            assert values["frame_start"] == self.FRAME_START
        finally:
            self._unload(engine, reloaded_id)

    @staticmethod
    def _write_and_load_existing(engine: Engine, tmp_path: Path) -> str:
        """Load the already-written project.yml (no rewrite)."""
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=tmp_path / "project_template.yml"))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        return load_result.project_id

    def test_delete_project_variable_writes_through_and_persists(self, engine: Engine, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.events.variable_events import (
            DeleteVariableRequest,
            DeleteVariableResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                DeleteVariableRequest(name="shot_code", lookup_scope=VariableScope.PROJECT_ONLY, project_id=project_id)
            )
            assert isinstance(result, DeleteVariableResultSuccess)
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert "shot_code" not in values
            assert "shot_code" not in (tmp_path / "project_template.yml").read_text()
        finally:
            self._unload(engine, project_id)

    def test_rename_project_variable_writes_through_and_persists(self, engine: Engine, tmp_path: Path) -> None:
        from griptape_nodes.retained_mode.events.variable_events import (
            RenameVariableRequest,
            RenameVariableResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                RenameVariableRequest(
                    name="shot_code",
                    new_name="shot_id",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, RenameVariableResultSuccess)
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert "shot_code" not in values
            assert values["shot_id"] == "sc042"
            assert "shot_id" in (tmp_path / "project_template.yml").read_text()
        finally:
            self._unload(engine, project_id)

    def test_type_mismatched_value_write_refused_cleanly(self, engine: Engine, tmp_path: Path) -> None:
        """Writing a str to an int-typed project variable fails cleanly — no crash, no mutation, no file change.

        The write boundary gates value-vs-declared-type agreement BEFORE mutating, because
        persistence goes through ProjectVariableDef's strict schema: an unguarded mismatch
        would raise at persist time, after the in-memory write was already acknowledged.
        """
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableValueRequest,
            SetVariableValueResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            file_before = (tmp_path / "project_template.yml").read_text()
            result = engine.handle_request(
                SetVariableValueRequest(
                    name="frame_start",
                    value="not_a_number",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariableValueResultFailure)
            assert "'int'" in str(result.result_details)
            # Layer and file both untouched.
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["frame_start"] == self.FRAME_START
            assert (tmp_path / "project_template.yml").read_text() == file_before
        finally:
            self._unload(engine, project_id)

    def test_unsupported_type_write_refused_cleanly(self, engine: Engine, tmp_path: Path) -> None:
        """Setting a project variable's type to something outside str/int fails cleanly."""
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableTypeRequest,
            SetVariableTypeResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                SetVariableTypeRequest(
                    name="shot_code",
                    type="JSON",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariableTypeResultFailure)
            assert "only support" in str(result.result_details)
            stored = {v.name: v for v in engine.variables_manager.stored_project_variables(project_id)}
            assert stored["shot_code"].type == "str"
        finally:
            self._unload(engine, project_id)

    def test_type_change_disagreeing_with_value_refused_cleanly(self, engine: Engine, tmp_path: Path) -> None:
        """Re-typing shot_code (value 'sc042') to int fails: the stored value wouldn't agree."""
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableTypeRequest,
            SetVariableTypeResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                SetVariableTypeRequest(
                    name="shot_code",
                    type="int",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariableTypeResultFailure)
        finally:
            self._unload(engine, project_id)

    def test_deprecated_batch_set_refuses_project_variable(self, engine: Engine, tmp_path: Path) -> None:
        """The frozen SetVariables shim refuses even a READ_WRITE project variable.

        Deliberate divergence from SetVariableValueRequest (which writes through): the
        shim is deprecated with zero senders and keeps its pre-#5142 behavior, so #5143
        can delete it without unwinding a project write path.
        """
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariablesRequest,
            SetVariablesResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                SetVariablesRequest(
                    variables={"shot_code": "sc777"},
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, SetVariablesResultFailure)
            assert "SetVariableValueRequest" in str(result.result_details)
            # Untouched in the layer:
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["shot_code"] == "sc042"
        finally:
            self._unload(engine, project_id)

    def test_rename_project_variable_to_existing_stored_name_refused(self, engine: Engine, tmp_path: Path) -> None:
        """Renaming one stored project variable onto another is a same-layer collision."""
        from griptape_nodes.retained_mode.events.variable_events import (
            RenameVariableRequest,
            RenameVariableResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            result = engine.handle_request(
                RenameVariableRequest(
                    name="shot_code",
                    new_name="frame_start",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, RenameVariableResultFailure)
            assert "already exists" in str(result.result_details)
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["shot_code"] == "sc042"
        finally:
            self._unload(engine, project_id)

    def test_rename_project_variable_to_own_projects_reserved_name_refused(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        """The reserved gate uses the variable's OWN project, not the current one.

        The loaded project declares a `dailies` directory — a computed (reserved) name in
        THAT project only. The current project (system defaults) has no such directory, so
        a gate that consulted the current project's reserved set (the pre-fix behavior)
        would let this rename through, stranding a permanently-shadowed stored entry.
        """
        from griptape_nodes.retained_mode.events.variable_events import (
            RenameVariableRequest,
            RenameVariableResultFailure,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        extra_yaml = (
            self.VARIABLES_YAML
            + '\ndirectories:\n  dailies:\n    path_macro: "{workspace_dir}/dailies"\n    description: "Dailies"\n'
        )
        project_id = self._write_and_load(engine, tmp_path, extra_yaml)
        try:
            # Sanity: the discriminator is real — reserved in the loaded project, not in the current one.
            pm = engine.project_manager
            assert "dailies" in pm.project_computed_names(project_id=project_id)
            assert "dailies" not in pm.project_computed_names(project_id=None)

            result = engine.handle_request(
                RenameVariableRequest(
                    name="shot_code",
                    new_name="dailies",
                    lookup_scope=VariableScope.PROJECT_ONLY,
                    project_id=project_id,
                )
            )
            assert isinstance(result, RenameVariableResultFailure)
            assert "reserved" in str(result.result_details)
        finally:
            self._unload(engine, project_id)

    def test_delete_inherited_variable_tombstones_and_survives_reload(self, engine: Engine, tmp_path: Path) -> None:
        """Deleting a PARENT-inherited variable emits a null tombstone that survives reload.

        Child-declared deletions just omit the entry; inherited deletions must write
        `name: null` so the parent's value doesn't resurrect on the next load.
        """
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )
        from griptape_nodes.retained_mode.events.variable_events import (
            DeleteVariableRequest,
            DeleteVariableResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        # Parent declares the variable; child inherits it.
        parent_yml = tmp_path / "parent.yml"
        parent_yml.write_text(
            DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE)
            + "\nvariables:\n  studio_code:\n    value: mtl\n"
        )
        parent_load = engine.handle_request(LoadProjectTemplateRequest(project_path=parent_yml))
        assert isinstance(parent_load, LoadProjectTemplateResultSuccess)

        child_yml = tmp_path / "child.yml"
        child_yml.write_text(
            DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE) + "\nparent_project_path: ./parent.yml\n"
        )
        child_load = engine.handle_request(LoadProjectTemplateRequest(project_path=child_yml))
        assert isinstance(child_load, LoadProjectTemplateResultSuccess)
        child_id = child_load.project_id

        try:
            # Inherited into the child's stored layer:
            values = engine.variables_manager.stored_project_variable_values(child_id)
            assert values.get("studio_code") == "mtl"

            result = engine.handle_request(
                DeleteVariableRequest(name="studio_code", lookup_scope=VariableScope.PROJECT_ONLY, project_id=child_id)
            )
            assert isinstance(result, DeleteVariableResultSuccess)
            # Tombstone written (null entry), not just omitted. The dumper quotes keys.
            assert '"studio_code": null' in child_yml.read_text()

            # Reload from disk: the parent value must NOT resurrect.
            self._unload(engine, child_id)
            reload_result = engine.handle_request(LoadProjectTemplateRequest(project_path=child_yml))
            assert isinstance(reload_result, LoadProjectTemplateResultSuccess)
            child_id = reload_result.project_id
            values_after = engine.variables_manager.stored_project_variable_values(child_id)
            assert "studio_code" not in values_after
        finally:
            self._unload(engine, child_id)
            self._unload(engine, parent_load.project_id)

    def test_persist_with_no_backing_file_returns_error(self, engine: Engine) -> None:
        """A project with no file path (e.g. system defaults) reports it can't persist."""
        from griptape_nodes.retained_mode.managers.project_manager import SYSTEM_DEFAULTS_KEY

        pm = engine.project_manager
        error = pm.persist_project_variables(SYSTEM_DEFAULTS_KEY)
        assert error is not None
        assert "no backing file" in error

        # And an unloaded project reports that too.
        error = pm.persist_project_variables("never_loaded_project")
        assert error is not None
        assert "not loaded" in error

    def test_persist_failure_logs_warning_but_write_succeeds(
        self, engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The eager-persist contract: a disk failure logs a warning; the acknowledged in-memory write stands."""
        from griptape_nodes.files.file import FileWriteError
        from griptape_nodes.retained_mode.events.os_events import FileIOFailureReason
        from griptape_nodes.retained_mode.events.variable_events import (
            SetVariableValueRequest,
            SetVariableValueResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            with (
                patch(
                    "griptape_nodes.retained_mode.managers.project_manager.File.write_text",
                    side_effect=FileWriteError(FileIOFailureReason.DISK_FULL, "disk full"),
                ),
                caplog.at_level(logging.WARNING, logger="griptape_nodes"),
            ):
                result = engine.handle_request(
                    SetVariableValueRequest(
                        name="shot_code",
                        value="sc999",
                        lookup_scope=VariableScope.PROJECT_ONLY,
                        project_id=project_id,
                    )
                )
            # The in-memory write is acknowledged despite the persist failure...
            assert isinstance(result, SetVariableValueResultSuccess)
            values = engine.variables_manager.stored_project_variable_values(project_id)
            assert values["shot_code"] == "sc999"
            # ...and the failure is surfaced in the log, naming the project.
            assert any("not persisted" in record.message for record in caplog.records)
            # The file kept its pre-write content.
            assert "sc999" not in (tmp_path / "project_template.yml").read_text()
        finally:
            self._unload(engine, project_id)

    def test_hypothetical_read_of_stored_variable(self, engine: Engine, tmp_path: Path) -> None:
        """A loaded-but-not-current project's stored variables are readable via project_id."""
        from griptape_nodes.retained_mode.events.variable_events import (
            GetVariableRequest,
            GetVariableResultSuccess,
        )
        from griptape_nodes.retained_mode.variable_types import VariableScope

        project_id = self._write_and_load(engine, tmp_path, self.VARIABLES_YAML)
        try:
            # Current project stays whatever it was — read the OTHER project by id.
            result = engine.handle_request(
                GetVariableRequest(name="shot_code", lookup_scope=VariableScope.PROJECT_ONLY, project_id=project_id)
            )
            assert isinstance(result, GetVariableResultSuccess)
            assert result.variable.value == "sc042"
        finally:
            self._unload(engine, project_id)


class TestCurrentProjectChangedReachesClients:
    """A project switch has to tell out-of-process listeners, not just in-process ones.

    ``broadcast_app_event`` only walks ``EventManager._app_event_listeners``, which live
    in this process. An editor learns about a switch from an ``AppEvent`` on the wire, so
    a switch announced only by broadcast leaves every connected client rendering the
    previous project's config until it remounts and refetches.
    """

    @staticmethod
    def _load(engine: Engine, tmp_path: Path) -> str:
        from griptape_nodes.retained_mode.events.project_events import (
            LoadProjectTemplateRequest,
            LoadProjectTemplateResultSuccess,
        )

        project_yml = tmp_path / "project_template.yml"
        project_yml.write_text(DEFAULT_PROJECT_TEMPLATE.to_overlay_yaml(DEFAULT_PROJECT_TEMPLATE))
        load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
        assert isinstance(load_result, LoadProjectTemplateResultSuccess)
        return load_result.project_id

    @staticmethod
    def _published_project_changes(published: list[Any]) -> list[Any]:
        """The CurrentProjectChanged payloads among published events."""
        from griptape_nodes.retained_mode.events.app_events import CurrentProjectChanged
        from griptape_nodes.retained_mode.events.base_events import AppEvent

        return [
            event.payload
            for event in published
            if isinstance(event, AppEvent) and isinstance(event.payload, CurrentProjectChanged)
        ]

    def test_switch_publishes_the_change_so_clients_receive_it(self, engine: Engine, tmp_path: Path) -> None:
        """The switch is handed to the publish path, which is what feeds the IPC transports."""
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        project_id = self._load(engine, tmp_path)
        original_workspace = engine.config_manager.workspace_path

        published: list[Any] = []
        try:
            with patch.object(engine.event_manager, "put_event", side_effect=published.append):
                engine.handle_request(SetCurrentProjectRequest(project_id=project_id))

            changes = self._published_project_changes(published)
            assert len(changes) == 1, "a project switch must publish exactly one CurrentProjectChanged"
            assert changes[0].project_id == project_id
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace

    def test_switch_to_the_same_project_publishes_nothing(self, engine: Engine, tmp_path: Path) -> None:
        """Re-activating the current project is not a change, so clients are left alone."""
        from griptape_nodes.retained_mode.events.project_events import SetCurrentProjectRequest

        project_id = self._load(engine, tmp_path)
        original_workspace = engine.config_manager.workspace_path

        published: list[Any] = []
        try:
            engine.handle_request(SetCurrentProjectRequest(project_id=project_id))
            with patch.object(engine.event_manager, "put_event", side_effect=published.append):
                engine.handle_request(SetCurrentProjectRequest(project_id=project_id))

            assert self._published_project_changes(published) == []
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace


class TestUnsavedWorkflowDirFromSaveSituation:
    """Rung 4 of `_resolve_workflow_dir`: the folder a never-saved workflow would be saved into.

    Read from the `save_workflow` situation rather than assumed to be the workspace root, so a
    template that anchors workflow saves elsewhere gets its own folder.
    """

    def _project_manager(
        self, save_workflow_macro: str | None, stored_project_variables: dict[str, str | int] | None = None
    ) -> ProjectManager:
        """A ProjectManager whose `save_workflow` macro is `save_workflow_macro` (None removes it)."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.common.project_templates.situation import BuiltInSituation
        from griptape_nodes.retained_mode.managers.project_manager import ProjectInfo

        template = DEFAULT_PROJECT_TEMPLATE.model_copy(deep=True)
        if save_workflow_macro is None:
            del template.situations[BuiltInSituation.SAVE_WORKFLOW]
        else:
            template.situations[BuiltInSituation.SAVE_WORKFLOW].macro = save_workflow_macro

        mock_config = Mock()
        mock_config.workspace_path = Path("/workspace")
        mock_config.get_config_value.return_value = "staticfiles"
        pm = ProjectManager(Mock(), mock_config, Mock())

        project_path = Path("/test/project.yml")
        project_id = str(project_path)
        validation = ProjectValidationInfo(status=ProjectValidationStatus.GOOD)
        project_info = ProjectInfo(
            project_id=project_id,
            project_file_path=project_path,
            project_base_dir=project_path.parent,
            template=template,
            validation=validation,
            parsed_situation_schemas=pm._parse_situation_macros(template.situations, validation),
            parsed_directory_schemas=pm._parse_directory_macros(template.directories, validation),
        )
        pm._successfully_loaded_project_templates[project_id] = project_info
        pm._current_project_id = project_id

        mock_context_manager = Mock()
        mock_context_manager.has_current_workflow.return_value = True
        mock_context_manager.get_current_workflow_name.return_value = "unsaved:abc"
        pm._engine = MagicMock()
        pm._engine.only_open_workflow_or_none.return_value = None
        pm._engine.context_manager = mock_context_manager
        # The probe resolves through on_get_path_for_macro_request, which consults stored project
        # variables. A MagicMock's return value is not a mapping it can walk.
        pm._engine.variables_manager.stored_project_variable_values.return_value = stored_project_variables or {}

        return pm

    def _expected_dir(self, *parts: str) -> str:
        """A workspace-anchored folder, anchored the way the resolution anchors it.

        The resolved path is fully absolute, which on Windows means a drive letter that a bare
        `Path("/workspace")` does not carry, so the expectation has to go through the same call.
        """
        return str(resolve_path_safely(Path("/workspace", *parts)))

    def _resolve_workflow_dir(self, pm: ProjectManager, workflow_dir_requests: list[str] | None = None) -> str:
        """Resolve `{workflow_dir}` without a saved file.

        Every request for the `workflow_dir` builtin made during the resolution is appended to
        `workflow_dir_requests`, so a test can bound how far the situation probe re-enters.
        """
        recorded = workflow_dir_requests if workflow_dir_requests is not None else []
        real_get_builtin = ProjectManager._get_builtin_variable_value

        def counting_get_builtin(
            pm_self: ProjectManager, var_name: str, project_info: ProjectInfo, workflow: WorkflowRuntime | None
        ) -> str:
            if var_name == "workflow_dir":
                recorded.append(var_name)
            return real_get_builtin(pm_self, var_name, project_info, workflow)

        registered_unsaved = Mock()
        registered_unsaved.absolute_path = None
        registered_unsaved.working_directory = None
        cast("MagicMock", pm._engine).workflow_registry.get.return_value = registered_unsaved
        with patch.object(ProjectManager, "_get_builtin_variable_value", counting_get_builtin):
            project_info = pm._successfully_loaded_project_templates[cast("str", pm._current_project_id)]
            return pm._resolve_workflow_dir(project_info, WorkflowRuntime("unsaved-workflow", engine=MagicMock()))

    def test_default_macro_answers_the_workspace_root(self) -> None:
        """The shipped `{workspace_dir}/{sub_dirs?:/}...` macro puts a workflow at the root."""
        pm = self._project_manager("{workspace_dir}/{sub_dirs?:/}{file_name_base}.{file_extension}")

        assert self._resolve_workflow_dir(pm) == self._expected_dir()

    @pytest.mark.parametrize("registered", [False, True])
    def test_relocated_macro_answers_its_own_folder(self, *, registered: bool) -> None:
        """The point of reading the situation: a template that saves elsewhere is answered with it.

        Before, this returned the workspace root while the first save wrote to `workflows/`, so
        every `{workflow_dir}`-anchored path pointed somewhere the workflow was never going to be.
        """
        pm = self._project_manager("{workspace_dir}/workflows/{sub_dirs?:/}{file_name_base}.{file_extension}")
        if not registered:
            cast("MagicMock", pm._engine).workflow_registry.has_workflow_with_name.return_value = False

        assert self._resolve_workflow_dir(pm) == self._expected_dir("workflows")

    def test_sub_dirs_is_omitted_rather_than_guessed(self) -> None:
        """`sub_dirs` is a per-save choice, so the prediction leaves it out instead of inventing one.

        The optional block drops cleanly, which is what makes the folder -- not the filename --
        the only thing this rung reads out of the macro.
        """
        pm = self._project_manager("{workspace_dir}/{sub_dirs?:/}{file_name_base}.{file_extension}")

        assert "sub_dirs" not in self._resolve_workflow_dir(pm)

    def test_macro_naming_workflow_dir_does_not_recurse(self) -> None:
        """A `save_workflow` macro naming `{workflow_dir}` resolves it once, not repeatedly.

        Asserting on the returned folder alone would not catch a loop: the resolution degrades to
        the workspace root either way, just after exhausting the stack. Bounding the number of
        requests is what pins the reentrancy guard down.
        """
        pm = self._project_manager("{workflow_dir}/{file_name_base}.{file_extension}")
        workflow_dir_requests: list[str] = []

        resolved = self._resolve_workflow_dir(pm, workflow_dir_requests)

        assert resolved == self._expected_dir()
        assert len(workflow_dir_requests) == 1

    def test_macro_reaching_workflow_dir_through_a_directory_does_not_recurse(self) -> None:
        """The loop can also run through a directory, which is the shape every v1 default has.

        `{outputs}` is `{workflow_dir?:/}outputs`, so a `save_workflow` macro that names no builtin
        at all still reaches `workflow_dir`. Scanning the situation macro's own variables would
        miss this, which is why the guard is a flag held across the whole probe. Unguarded, this
        case does not degrade: each pass appends another `outputs`, so the folder is corrupt.
        """
        pm = self._project_manager("{outputs}/{file_name_base}.{file_extension}")
        workflow_dir_requests: list[str] = []

        resolved = self._resolve_workflow_dir(pm, workflow_dir_requests)

        assert resolved == self._expected_dir("outputs")
        assert len(workflow_dir_requests) == 1

    def test_stored_project_variable_resolves_the_same_way_the_save_would(self) -> None:
        """A macro naming a stored project variable gets the folder the real save writes to.

        The save resolves through `on_get_path_for_macro_request`, which fills stored project
        variables. Resolving the macro with only this manager's own resolver could not see them,
        so it answered the workspace root while the save wrote somewhere else entirely.
        """
        pm = self._project_manager(
            "{workspace_dir}/{team_folder}/{file_name_base}.{file_extension}",
            stored_project_variables={"team_folder": "lighting"},
        )

        assert self._resolve_workflow_dir(pm) == self._expected_dir("lighting")

    def test_missing_situation_answers_the_workspace_root(self) -> None:
        """A template with no `save_workflow` situation still gets a usable folder."""
        pm = self._project_manager(None)

        assert self._resolve_workflow_dir(pm) == self._expected_dir()

    def test_unresolvable_macro_answers_the_workspace_root(self) -> None:
        """An undefined required variable falls back instead of failing the whole resolution."""
        pm = self._project_manager("{no_such_directory}/{file_name_base}.{file_extension}")

        assert self._resolve_workflow_dir(pm) == self._expected_dir()


class TestRefreshProjectTemplates:
    """Test ProjectManager.on_refresh_project_templates_request."""

    VALID_PROJECT_YAML = TestLoadRegisteredProjects.VALID_PROJECT_YAML

    @pytest.fixture
    def pm(self) -> ProjectManager:
        mock_event_manager = Mock()
        mock_config_manager = Mock()
        mock_config_manager.project_config = {}
        mock_config_manager.env_config = {}
        mock_config_manager.merged_config = {}
        mock_config_manager.get_config_value.return_value = []
        mock_config_manager.read_config_file_value.return_value = None
        return _without_seed(ProjectManager(mock_event_manager, mock_config_manager, Mock()))

    def _engine_reading_disk(self) -> MagicMock:
        """An engine whose ReadFileRequest reads the real file, failing when it does not exist."""
        from griptape_nodes.retained_mode.events.os_events import (
            FileIOFailureReason,
            ReadFileResultFailure,
            ReadFileResultSuccess,
        )

        def read_file(request: Any) -> object:
            path = Path(request.file_path)
            if not path.is_file():
                return ReadFileResultFailure(
                    failure_reason=FileIOFailureReason.FILE_NOT_FOUND, result_details="not found"
                )
            content = path.read_text()
            return ReadFileResultSuccess(
                content=content,
                file_size=len(content),
                mime_type="text/plain",
                encoding="utf-8",
                result_details="ok",
            )

        mock_engine = MagicMock()
        mock_engine.config_manager.discovery_max_depth = DEFAULT_MAX_SEARCH_DEPTH
        mock_engine.ahandle_request = AsyncMock(side_effect=read_file)
        return mock_engine

    def _register(self, pm: ProjectManager, entries: list[str | dict]) -> None:
        from griptape_nodes.retained_mode.managers.settings import PROJECTS_TO_REGISTER_KEY

        def get_config_value_side_effect(key: str, default: object = None, **_: object) -> object:
            if key == PROJECTS_TO_REGISTER_KEY:
                return entries
            return default

        cast("Mock", pm._config_manager).get_config_value.side_effect = get_config_value_side_effect

    @pytest.mark.asyncio
    async def test_directory_mounted_after_boot_loads_on_refresh(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A registered directory that was unreachable at boot loads on refresh and leaves no failure behind."""
        from griptape_nodes.retained_mode.events.project_events import (
            ListProjectTemplatesRequest,
            RefreshProjectTemplatesRequest,
        )
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        drive = tmp_path / "drive"
        self._register(pm, [str(drive)])
        mock_engine = self._engine_reading_disk()

        with (
            patch.object(pm, "_engine", mock_engine),
            patch.object(pm, "_register_project_path"),
            patch.object(pm, "_build_id_index", new=AsyncMock(return_value={})),
        ):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm._load_registered_projects()
            before = await pm.on_list_project_templates_request(ListProjectTemplatesRequest())
            assert before.successfully_loaded == []
            assert [info.project_id for info in before.failed_to_load] == [str(canonicalize_for_identity(drive))]

            project_file = drive / "show" / WORKSPACE_PROJECT_FILE
            project_file.parent.mkdir(parents=True)
            project_file.write_text(self.VALID_PROJECT_YAML)

            result = await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        assert result.succeeded()
        assert str(canonicalize_for_identity(project_file)) in pm._successfully_loaded_project_templates
        # The boot-time MISSING entry under the directory path is what kept it in failed_to_load.
        assert canonicalize_for_identity(drive) not in pm._registered_template_status

    @pytest.mark.asyncio
    async def test_still_missing_file_stays_failed(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A registered file that is still unreachable is listed as failed after refresh."""
        from griptape_nodes.common.project_templates import ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import RefreshProjectTemplatesRequest

        missing = canonicalize_for_identity(tmp_path / "missing.yml")
        self._register(pm, [str(missing)])
        mock_engine = self._engine_reading_disk()

        with patch.object(pm, "_engine", mock_engine), patch.object(pm, "_register_project_path"):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm._load_registered_projects()
            await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        assert pm._registered_template_status[missing].status == ProjectValidationStatus.MISSING

    @pytest.mark.asyncio
    async def test_loaded_project_keeps_its_status(self, pm: ProjectManager, tmp_path: Path) -> None:
        """Refresh does not drop the status of a registered project that is already loaded."""
        from griptape_nodes.retained_mode.events.project_events import RefreshProjectTemplatesRequest

        project_file = canonicalize_for_identity(tmp_path / "project.yml")
        project_file.write_text(self.VALID_PROJECT_YAML)
        self._register(pm, [str(project_file)])
        mock_engine = self._engine_reading_disk()

        with patch.object(pm, "_engine", mock_engine), patch.object(pm, "_register_project_path"):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm._load_registered_projects()
            status_before = pm._registered_template_status[project_file]
            await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        assert pm._registered_template_status[project_file] is status_before

    @pytest.mark.asyncio
    async def test_failure_inside_directory_that_is_gone_is_cleared(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A discovered file that failed and has since been removed is no longer reported as failed."""
        from griptape_nodes.retained_mode.events.project_events import RefreshProjectTemplatesRequest
        from griptape_nodes.retained_mode.managers.project_manager import WORKSPACE_PROJECT_FILE

        drive = tmp_path / "drive"
        broken = drive / "broken" / WORKSPACE_PROJECT_FILE
        broken.parent.mkdir(parents=True)
        broken.write_text("not: [valid")
        good = drive / "good" / WORKSPACE_PROJECT_FILE
        good.parent.mkdir()
        good.write_text(self.VALID_PROJECT_YAML)
        self._register(pm, [str(drive)])
        mock_engine = self._engine_reading_disk()

        with patch.object(pm, "_engine", mock_engine), patch.object(pm, "_register_project_path"):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm._load_registered_projects()
            assert canonicalize_for_identity(broken) in pm._registered_template_status

            broken.unlink()
            await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        assert canonicalize_for_identity(broken) not in pm._registered_template_status
        assert str(canonicalize_for_identity(good)) in pm._successfully_loaded_project_templates

    @pytest.mark.asyncio
    async def test_failure_outside_registered_paths_is_kept(self, pm: ProjectManager, tmp_path: Path) -> None:
        """A failure discovery won't revisit, such as an unregistered file loaded by hand, survives refresh."""
        from griptape_nodes.common.project_templates import ProjectValidationInfo, ProjectValidationStatus
        from griptape_nodes.retained_mode.events.project_events import RefreshProjectTemplatesRequest

        unregistered = canonicalize_for_identity(tmp_path / "elsewhere" / "project.yml")
        pm._registered_template_status[unregistered] = ProjectValidationInfo(status=ProjectValidationStatus.MISSING)
        self._register(pm, [str(tmp_path / "drive")])
        mock_engine = self._engine_reading_disk()

        with patch.object(pm, "_engine", mock_engine), patch.object(pm, "_register_project_path"):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        assert unregistered in pm._registered_template_status

    @pytest.mark.asyncio
    async def test_invalid_entry_warns_once_per_refresh(
        self, pm: ProjectManager, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Refresh selects the registered entries once, so an invalid entry's warning is logged once."""
        from griptape_nodes.retained_mode.events.project_events import RefreshProjectTemplatesRequest

        self._register(pm, [str(tmp_path / "drive"), {"not_a_platform": "x"}])
        mock_engine = self._engine_reading_disk()

        with (
            patch.object(pm, "_engine", mock_engine),
            patch.object(pm, "_register_project_path"),
            caplog.at_level(logging.WARNING, logger="griptape_nodes"),
        ):
            cast("Mock", pm._event_manager).evaluate_authorization_checkpoint.return_value = None
            await pm.on_refresh_project_templates_request(RefreshProjectTemplatesRequest())

        skipped = [r for r in caplog.records if r.getMessage().startswith("Skipping")]
        assert len(skipped) == 1


def test_default_temp_location_resolves_through_project(engine: Engine) -> None:
    """The default project resolves its temp directory under the workspace."""
    expected = engine.config_manager.workspace_path / "temp"

    result = engine.handle_request(
        GetPathForMacroRequest(parsed_macro=macro_parser.ParsedMacro("{temp}"), variables={})
    )
    assert isinstance(result, GetPathForMacroResultSuccess)
    assert result.absolute_path.is_absolute()
    assert canonicalize_for_identity(result.absolute_path) == canonicalize_for_identity(expected)
