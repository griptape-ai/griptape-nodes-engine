"""Tests for inter-library dependency resolution (GH#4740)."""

import logging
import subprocess
import sys
import sysconfig
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
import semver

from griptape_nodes.node_library.library_declarations import (
    LibraryDependencyDeclaration,
    SuggestedWorkerMode,
    WorkerMode,
)
from griptape_nodes.node_library.library_registry import (
    Dependencies,
    LibraryNameAndVersion,
    LibrarySchema,
)
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ResultDetails
from griptape_nodes.retained_mode.events.library_events import (
    DownloadLibraryRequest,
    DownloadLibraryResultFailure,
    DownloadLibraryResultSuccess,
    InstallLibraryDependenciesRequest,
    InstallLibraryDependenciesResultFailure,
    InstallLibraryDependenciesResultSuccess,
    LoadLibraryMetadataFromFileResultFailure,
    LoadLibraryMetadataFromFileResultSuccess,
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultFailure,
    RegisterLibraryFromRequirementSpecifierRequest,
    RegisterLibraryFromRequirementSpecifierResultSuccess,
)
from griptape_nodes.retained_mode.managers.fitness_problems.libraries import (
    DependencyInstallationFailedProblem,
    LibraryDependencyProblem,
    ShadowedEnginePackagesProblem,
)
from griptape_nodes.retained_mode.managers.library.dependencies import (
    DependencyInstallCounts,
    DependencyInstallError,
    describe_dependency_install,
)
from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
from griptape_nodes.retained_mode.managers.settings import (
    LIBRARIES_TO_REGISTER_KEY,
    LibraryDependencyInstallBehavior,
)
from griptape_nodes.utils.version_utils import ShadowedPackage


class TestLibraryDependencyDeclaration:
    """Tests for the LibraryDependencyDeclaration declaration type."""

    def test_required_dep(self) -> None:
        decl = LibraryDependencyDeclaration(url="griptape-ai/griptape-nodes-library-opencolorio@v1.2.0")
        assert decl.url == "griptape-ai/griptape-nodes-library-opencolorio@v1.2.0"
        assert decl.required is True

    def test_optional_dep(self) -> None:
        decl = LibraryDependencyDeclaration(url="griptape-ai/griptape-nodes-library-opencolorio@v1.2.0", required=False)
        assert decl.required is False

    def test_round_trips_as_library_declaration(self) -> None:
        """LibraryDependencyDeclaration serializes/deserializes correctly via the discriminated union."""
        from griptape_nodes.node_library.library_registry import LibraryMetadata

        meta = LibraryMetadata.model_validate(
            {
                "author": "test",
                "description": "test",
                "library_version": "1.0.0",
                "engine_version": "0.10.0",
                "tags": [],
                "declarations": [
                    {"type": "library_dependency", "url": "griptape-ai/lib-a@v1.0.0", "required": True},
                    {"type": "library_dependency", "url": "griptape-ai/lib-b@v2.0.0", "required": False},
                ],
            }
        )
        lib_deps = [d for d in meta.declarations if isinstance(d, LibraryDependencyDeclaration)]
        assert lib_deps[0].url == "griptape-ai/lib-a@v1.0.0"
        assert lib_deps[0].required is True
        assert lib_deps[1].required is False

    def test_dependencies_has_no_library_dependencies_field(self) -> None:
        deps = Dependencies()
        assert not hasattr(deps, "library_dependencies")

    def test_schema_version_bumped(self) -> None:
        # Dependency declarations arrived in 0.13.0. Later bumps keep them.
        assert semver.VersionInfo.parse(LibrarySchema.LATEST_SCHEMA_VERSION) >= semver.VersionInfo.parse("0.13.0")


class TestLibraryDependencyProblem:
    """Tests for the LibraryDependencyProblem fitness problem."""

    def test_single_problem_message(self) -> None:
        problem = LibraryDependencyProblem(
            dependency_name="griptape-ai/griptape-nodes-library-opencolorio@v1.2.0",
            error_message="Clone failed",
        )
        msg = LibraryDependencyProblem.collate_problems_for_display([problem])
        assert "griptape-ai/griptape-nodes-library-opencolorio@v1.2.0" in msg
        assert "Clone failed" in msg

    def test_multiple_problems_message_includes_errors(self) -> None:
        problems = [
            LibraryDependencyProblem(dependency_name="dep-a@v1", error_message="err1"),
            LibraryDependencyProblem(dependency_name="dep-b@v2", error_message="err2"),
        ]
        msg = LibraryDependencyProblem.collate_problems_for_display(problems)
        assert "dep-a@v1" in msg
        assert "dep-b@v2" in msg
        assert "err1" in msg
        assert "err2" in msg


def _make_lib_info() -> LibraryManager.LibraryInfo:
    """Create a LibraryInfo in EVALUATED state ready for the dep-resolution step."""
    return LibraryManager.LibraryInfo(
        lifecycle_state=LibraryManager.LibraryLifecycleState.EVALUATED,
        library_path="/mock.json",
        is_sandbox=False,
        library_name="test_lib",
        library_version="1.0.0",
        fitness=LibraryManager.LibraryFitness.GOOD,
        problems=[],
    )


def _make_schema_mock(library_dependencies: list[str] | None, *, optional: bool = False) -> MagicMock:
    schema = MagicMock()
    schema.name = "test_lib"
    schema.metadata.library_version = "1.0.0"
    schema.metadata.declarations = (
        [LibraryDependencyDeclaration(url=url, required=not optional) for url in library_dependencies]
        if library_dependencies is not None
        else []
    )
    return schema


def _metadata_success(schema: MagicMock) -> LoadLibraryMetadataFromFileResultSuccess:
    return LoadLibraryMetadataFromFileResultSuccess(
        library_schema=schema,
        file_path="/mock.json",
        git_remote=None,
        git_ref=None,
        enabled=True,
        is_registered=False,
        result_details=ResultDetails(message="OK", level=20),
    )


# Sentinel failure used to stop the lifecycle after EVALUATED without entering the LOADED step.
_INSTALL_STOP = InstallLibraryDependenciesResultFailure(result_details="stop-sentinel")

# For the cases that need the install to SUCCEED: the lifecycle then leaves EVALUATED, and the
# metadata sentinel stops it at the load step instead.
_INSTALL_DONE = InstallLibraryDependenciesResultSuccess(
    library_name="test_lib",
    dependencies_installed=0,
    result_details=ResultDetails(message="OK", level=20),
)
_METADATA_STOP = LoadLibraryMetadataFromFileResultFailure(
    library_path="/mock.json",
    library_name="test_lib",
    status=LibraryManager.LibraryFitness.UNUSABLE,
    problems=[],
    library_version=None,
    result_details=ResultDetails(message="stop-sentinel", level=40),
)


class TestLibraryDependencyResolution:
    """Tests for library dependency resolution in the EVALUATED lifecycle step.

    Each test drives _progress_library_through_lifecycle with a LibraryInfo pre-set
    to EVALUATED and mocks install_library_dependencies_request to return failure so
    the lifecycle stops cleanly after the dependency-resolution block, without needing
    to mock the full LOADED phase (node imports, LibraryRegistry, sys.path, etc.).
    """

    @pytest.mark.asyncio
    async def test_no_library_dependencies_skips_download(self, engine: Engine) -> None:
        """A library with no library_dependencies does not call download_library_request."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(_make_schema_mock(None)),
            ),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_library_dependencies_skips_download(self, engine: Engine) -> None:
        """A library with library_dependencies=[] does not call download_library_request."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(_make_schema_mock([])),
            ),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_tracked_dependency_skips_download(self, engine: Engine) -> None:
        """If the dep repo name appears in an existing tracked path with healthy state, download is skipped."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/griptape-nodes-library-opencolorio@v1.2.0"])

        existing_dep_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.LOADED,
            library_path="/workspace/libraries/griptape-nodes-library-opencolorio/griptape_nodes_library.json",
            is_sandbox=False,
            library_name="griptape-nodes-library-opencolorio",
            library_version="1.2.0",
            fitness=LibraryManager.LibraryFitness.GOOD,
            problems=[],
        )
        existing_paths = {
            "/workspace/libraries/griptape-nodes-library-opencolorio/griptape_nodes_library.json": existing_dep_info,
            "/mock.json": lib_info,
        }

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", existing_paths),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_dependency_triggers_download(self, engine: Engine) -> None:
        """A dep not yet tracked causes download_library_request to be called with correct args."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-dep@v1.0.0"])

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(
                mgr.git_operations,
                "download_library_request",
                new_callable=AsyncMock,
                return_value=DownloadLibraryResultSuccess(
                    library_name="nodes-dep",
                    library_path="/workspace/libraries/nodes-dep/griptape_nodes_library.json",
                    result_details="Downloaded",
                ),
            ) as mock_download,
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_called_once()
        req = mock_download.call_args[0][0]
        assert req.git_url == "https://github.com/griptape-ai/nodes-dep.git"
        assert req.branch_tag_commit == "v1.0.0"
        assert req.fail_on_exists is False
        assert req.auto_register is True

    @pytest.mark.asyncio
    async def test_dependency_failure_marks_library_unusable(self, engine: Engine) -> None:
        """When a dependency download fails, the library gets LibraryDependencyProblem and UNUSABLE fitness."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-bad@v1.0.0"])

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request") as mock_install,
            patch.object(
                mgr.git_operations,
                "download_library_request",
                new_callable=AsyncMock,
                return_value=DownloadLibraryResultFailure(result_details="Clone failed"),
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            result = await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert isinstance(result, RegisterLibraryFromFileResultFailure)
        mock_install.assert_not_called()
        assert lib_info.fitness == LibraryManager.LibraryFitness.UNUSABLE
        dep_problems = [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]
        assert len(dep_problems) == 1
        assert "griptape-ai/nodes-bad@v1.0.0" in dep_problems[0].dependency_name

    @pytest.mark.asyncio
    async def test_dependency_resolved_before_pip_install(self, engine: Engine) -> None:
        """Library dependency download happens before pip package installation."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-dep@v1.0.0"])

        call_order: list[str] = []

        async def mock_download(_request: object) -> DownloadLibraryResultSuccess:
            call_order.append("download")
            return DownloadLibraryResultSuccess(
                library_name="nodes-dep",
                library_path="/workspace/libraries/nodes-dep/griptape_nodes_library.json",
                result_details="Downloaded",
            )

        async def mock_install(_request: object) -> InstallLibraryDependenciesResultFailure:
            call_order.append("install")
            return _INSTALL_STOP

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", side_effect=mock_install),
            patch.object(mgr.git_operations, "download_library_request", side_effect=mock_download),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert "download" in call_order
        assert "install" in call_order
        assert call_order.index("download") < call_order.index("install")

    @pytest.mark.asyncio
    async def test_never_behavior_skips_required_dep_and_marks_flawed(self, engine: Engine) -> None:
        """When install behavior is 'never', required deps are skipped and library is FLAWED."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-dep@v1.0.0"])

        config_mock = MagicMock()
        config_mock.get_config_value.return_value = LibraryDependencyInstallBehavior.NEVER

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
            patch.object(engine, "_config_manager", config_mock),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()
        assert lib_info.fitness == LibraryManager.LibraryFitness.FLAWED
        dep_problems = [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]
        assert len(dep_problems) == 1
        assert "nodes-dep" in dep_problems[0].dependency_name

    @pytest.mark.asyncio
    async def test_never_behavior_skips_optional_dep_without_problem(self, engine: Engine) -> None:
        """When install behavior is 'never', optional deps are silently skipped."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-dep@v1.0.0"], optional=True)

        config_mock = MagicMock()
        config_mock.get_config_value.return_value = LibraryDependencyInstallBehavior.NEVER

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
            patch.object(engine, "_config_manager", config_mock),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()
        assert lib_info.fitness == LibraryManager.LibraryFitness.GOOD
        dep_problems = [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]
        assert len(dep_problems) == 0

    @pytest.mark.asyncio
    async def test_optional_dep_failure_does_not_fail_registration(self, engine: Engine) -> None:
        """When an optional dep download fails, the lifecycle continues past the dep block.

        Unlike a required dep failure (which returns early before pip install), an optional
        dep failure only logs a warning. The lifecycle proceeds to install_library_dependencies,
        so mock_install must be called and no LibraryDependencyProblem must be recorded.
        """
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-optional@v1.0.0"], optional=True)

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(
                mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP
            ) as mock_install,
            patch.object(
                mgr.git_operations,
                "download_library_request",
                new_callable=AsyncMock,
                return_value=DownloadLibraryResultFailure(result_details="Clone failed"),
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        # install was reached (we did NOT return early like required deps do)
        mock_install.assert_called()
        # no dependency problem recorded for an optional dep
        dep_problems = [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]
        assert len(dep_problems) == 0

    @pytest.mark.asyncio
    async def test_registration_failure_after_download_marks_library_unusable(self, engine: Engine) -> None:
        """When download_library_request returns failure, the dependent library is marked UNUSABLE and install is not reached."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/nodes-dep@v1.0.0"])

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request") as mock_install,
            patch.object(
                mgr.git_operations,
                "download_library_request",
                new_callable=AsyncMock,
                return_value=DownloadLibraryResultFailure(
                    result_details="downloaded but failed to register: schema error"
                ),
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            result = await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert isinstance(result, RegisterLibraryFromFileResultFailure)
        mock_install.assert_not_called()
        assert lib_info.fitness == LibraryManager.LibraryFitness.UNUSABLE
        dep_problems = [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]
        assert len(dep_problems) == 1

    @pytest.mark.asyncio
    async def test_failed_dep_already_in_tracker_triggers_download(self, engine: Engine) -> None:
        """A dep in _library_file_path_to_info but in FAILURE state is not treated as satisfied — download must still be attempted."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/griptape-nodes-library-opencolorio@v1.2.0"])

        failed_dep_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.FAILURE,
            library_path="/workspace/libraries/griptape-nodes-library-opencolorio/griptape_nodes_library.json",
            is_sandbox=False,
            library_name="griptape-nodes-library-opencolorio",
            library_version="1.2.0",
            fitness=LibraryManager.LibraryFitness.UNUSABLE,
            problems=[],
        )
        existing_paths = {
            "/workspace/libraries/griptape-nodes-library-opencolorio/griptape_nodes_library.json": failed_dep_info,
            "/mock.json": lib_info,
        }

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(
                mgr.git_operations,
                "download_library_request",
                new_callable=AsyncMock,
                return_value=DownloadLibraryResultSuccess(
                    library_name="griptape-nodes-library-opencolorio",
                    library_path="/workspace/libraries/griptape-nodes-library-opencolorio/griptape_nodes_library.json",
                    result_details="Downloaded",
                ),
            ) as mock_download,
            patch.object(mgr, "_library_file_path_to_info", existing_paths),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_called_once()

    @pytest.mark.asyncio
    async def test_dep_recognized_by_library_name_skips_download(self, engine: Engine) -> None:
        """A dep whose library_name matches repo name skips download even when its path has no matching component."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock(["griptape-ai/griptape-nodes-library-opencolorio@v1.2.0"])

        # Path parts do not contain 'griptape-nodes-library-opencolorio' — only library_name does.
        custom_path_dep_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.LOADED,
            library_path="/custom/monorepo/subdir/griptape_nodes_library.json",
            is_sandbox=False,
            library_name="griptape-nodes-library-opencolorio",
            library_version="1.2.0",
            fitness=LibraryManager.LibraryFitness.GOOD,
            problems=[],
        )
        existing_paths = {
            "/custom/monorepo/subdir/griptape_nodes_library.json": custom_path_dep_info,
            "/mock.json": lib_info,
        }

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr.git_operations, "download_library_request") as mock_download,
            patch.object(mgr, "_library_file_path_to_info", existing_paths),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        mock_download.assert_not_called()


def _make_lib_info_for_resolve(name: str, version: str = "1.0.0") -> LibraryManager.LibraryInfo:
    return LibraryManager.LibraryInfo(
        lifecycle_state=LibraryManager.LibraryLifecycleState.LOADED,
        library_path=f"/workspace/libraries/{name}/griptape_nodes_library.json",
        is_sandbox=False,
        library_name=name,
        library_version=version,
        fitness=LibraryManager.LibraryFitness.GOOD,
        problems=[],
    )


def _make_lib_registry_mock(
    library_dependencies: list[LibraryDependencyDeclaration] | None,
) -> MagicMock:
    """Return a mock object as returned by LibraryRegistry.get_library(name)."""
    lib_mock = MagicMock()
    lib_mock.get_library_data.return_value.metadata.declarations = library_dependencies or []
    return lib_mock


class TestResolveTransitiveLibraryDeps:
    """Tests for LibraryManager.resolve_transitive_library_deps()."""

    def test_no_deps_returns_initial(self, engine: Engine) -> None:
        """A library with no library_dependencies returns just the initial set."""
        mgr = engine.library_manager
        lib_a = _make_lib_registry_mock(library_dependencies=None)

        with patch(
            "griptape_nodes.node_library.library_registry.LibraryRegistry.get_library",
            side_effect=lambda name: lib_a if name == "lib-a" else (_ for _ in ()).throw(KeyError(name)),
        ):
            result = mgr.dependencies.resolve_transitive_library_deps([LibraryNameAndVersion("lib-a", "1.0.0")])

        assert [r.library_name for r in result] == ["lib-a"]

    def test_direct_dep_added(self, engine: Engine) -> None:
        """Library A declaring a library_dependency on Library B includes B in the result."""
        mgr = engine.library_manager
        dep_b = LibraryDependencyDeclaration(url="griptape-ai/lib-b@v1.0.0", required=True)
        lib_a = _make_lib_registry_mock(library_dependencies=[dep_b])
        lib_b = _make_lib_registry_mock(library_dependencies=None)
        info_b = _make_lib_info_for_resolve("lib-b")

        with (
            patch(
                "griptape_nodes.node_library.library_registry.LibraryRegistry.get_library",
                side_effect=lambda name: {"lib-a": lib_a, "lib-b": lib_b}[name],
            ),
            patch.object(
                mgr, "get_library_info_by_library_name", side_effect=lambda n: info_b if n == "lib-b" else None
            ),
        ):
            result = mgr.dependencies.resolve_transitive_library_deps([LibraryNameAndVersion("lib-a", "1.0.0")])

        names = {r.library_name for r in result}
        assert "lib-a" in names
        assert "lib-b" in names

    def test_transitive_dep_added(self, engine: Engine) -> None:
        """A→B→C chain results in all three libraries being included."""
        mgr = engine.library_manager
        dep_b = LibraryDependencyDeclaration(url="griptape-ai/lib-b@v1.0.0", required=True)
        dep_c = LibraryDependencyDeclaration(url="griptape-ai/lib-c@v1.0.0", required=True)
        lib_a = _make_lib_registry_mock(library_dependencies=[dep_b])
        lib_b = _make_lib_registry_mock(library_dependencies=[dep_c])
        lib_c = _make_lib_registry_mock(library_dependencies=None)
        info_b = _make_lib_info_for_resolve("lib-b")
        info_c = _make_lib_info_for_resolve("lib-c")

        with (
            patch(
                "griptape_nodes.node_library.library_registry.LibraryRegistry.get_library",
                side_effect=lambda name: {"lib-a": lib_a, "lib-b": lib_b, "lib-c": lib_c}[name],
            ),
            patch.object(mgr, "get_library_info_by_library_name", side_effect={"lib-b": info_b, "lib-c": info_c}.get),
        ):
            result = mgr.dependencies.resolve_transitive_library_deps([LibraryNameAndVersion("lib-a", "1.0.0")])

        assert {r.library_name for r in result} == {"lib-a", "lib-b", "lib-c"}

    def test_cycle_does_not_loop(self, engine: Engine) -> None:
        """A→B→A cycle terminates and includes both libraries exactly once."""
        mgr = engine.library_manager
        dep_b = LibraryDependencyDeclaration(url="griptape-ai/lib-b@v1.0.0", required=True)
        dep_a = LibraryDependencyDeclaration(url="griptape-ai/lib-a@v1.0.0", required=True)
        lib_a = _make_lib_registry_mock(library_dependencies=[dep_b])
        lib_b = _make_lib_registry_mock(library_dependencies=[dep_a])
        info_a = _make_lib_info_for_resolve("lib-a")
        info_b = _make_lib_info_for_resolve("lib-b")

        with (
            patch(
                "griptape_nodes.node_library.library_registry.LibraryRegistry.get_library",
                side_effect=lambda name: {"lib-a": lib_a, "lib-b": lib_b}[name],
            ),
            patch.object(mgr, "get_library_info_by_library_name", side_effect={"lib-a": info_a, "lib-b": info_b}.get),
        ):
            result = mgr.dependencies.resolve_transitive_library_deps([LibraryNameAndVersion("lib-a", "1.0.0")])

        assert {r.library_name for r in result} == {"lib-a", "lib-b"}

    def test_unregistered_dep_skipped(self, engine: Engine) -> None:
        """A dep that has no LibraryInfo is skipped without raising."""
        mgr = engine.library_manager
        dep_missing = LibraryDependencyDeclaration(url="griptape-ai/lib-missing@v1.0.0", required=True)
        lib_a = _make_lib_registry_mock(library_dependencies=[dep_missing])

        with (
            patch(
                "griptape_nodes.node_library.library_registry.LibraryRegistry.get_library",
                return_value=lib_a,
            ),
            patch.object(mgr, "get_library_info_by_library_name", return_value=None),
        ):
            result = mgr.dependencies.resolve_transitive_library_deps([LibraryNameAndVersion("lib-a", "1.0.0")])

        assert [r.library_name for r in result] == ["lib-a"]


class TestDownloadLibraryRequestAutoRegister:
    """Regression guard for silent-registration-failure bug (collindutter, PR #4752).

    Old code only logged a warning when auto-registration failed and returned
    DownloadLibraryResultSuccess anyway. The fix at lines 5139-5143 of library_manager.py
    propagates registration failure as DownloadLibraryResultFailure.
    """

    @pytest.mark.asyncio
    async def test_auto_register_failure_returns_download_failure(self, engine: Engine, tmp_path: Path) -> None:
        """When RegisterLibraryFromFileRequest fails, download_library_request must return DownloadLibraryResultFailure.

        Regression guard: old code only logged a warning on registration failure and fell through to
        DownloadLibraryResultSuccess.
        """
        import json as _json

        mgr = engine.library_manager
        tracked: dict = {}

        fake_json_path = str(tmp_path / "fake-library" / "griptape_nodes_library.json")
        fake_json_content = _json.dumps({"name": "fake-library"})

        mock_path_instance = AsyncMock()
        mock_path_instance.mkdir = AsyncMock(return_value=None)
        # exists() → True forces skip_clone path, avoiding actual git clone
        mock_path_instance.exists = AsyncMock(return_value=True)
        mock_path_instance.read_text = AsyncMock(return_value=fake_json_content)

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.git_operations.anyio.Path",
                return_value=mock_path_instance,
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.git_operations.find_file_in_directory",
                return_value=fake_json_path,
            ),
            patch.object(
                engine,
                "ahandle_request",
                new_callable=AsyncMock,
                return_value=RegisterLibraryFromFileResultFailure(result_details="schema validation error"),
            ),
            patch.object(mgr, "_library_file_path_to_info", tracked),
        ):
            result = await mgr.git_operations.download_library_request(
                DownloadLibraryRequest(
                    git_url="https://github.com/griptape-ai/fake-library.git",
                    download_directory=str(tmp_path),
                    auto_register=True,
                    fail_on_exists=False,
                )
            )

        assert isinstance(result, DownloadLibraryResultFailure)
        assert "downloaded but failed to register" in str(result.result_details)
        assert "fake-library" in str(result.result_details)


class TestAdvancedLibraryModuleLoads:
    """The advanced module is imported on the orchestrator, for every library.

    It executes in the engine process and its third-party imports resolve against the
    library venv, which the orchestrator builds for every library it registers.
    """

    def _make_schema(self, *, advanced_library_path: str | None) -> MagicMock:
        schema = MagicMock()
        schema.name = "test_lib"
        schema.metadata.library_version = "1.0.0"
        schema.metadata.declarations = []
        schema.advanced_library_path = advanced_library_path
        schema.settings = None
        return schema

    def _make_lib_info(self, *, state: LibraryManager.LibraryLifecycleState) -> LibraryManager.LibraryInfo:
        return LibraryManager.LibraryInfo(
            lifecycle_state=state,
            library_path="/mock.json",
            is_sandbox=False,
            library_name="test_lib",
            library_version="1.0.0",
            fitness=LibraryManager.LibraryFitness.GOOD,
        )

    @pytest.mark.asyncio
    async def test_the_advanced_module_is_loaded_and_handed_to_the_registry(self, engine: Engine) -> None:
        mgr = engine.library_manager
        lib_info = self._make_lib_info(state=LibraryManager.LibraryLifecycleState.DEPENDENCIES_INSTALLED)
        schema = self._make_schema(advanced_library_path="lib_advanced.py")
        advanced_instance = MagicMock()

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.environment, "add_library_paths_to_sys_path", new=AsyncMock()),
            patch.object(
                mgr.module_loading, "load_advanced_library_module", return_value=advanced_instance
            ) as mock_advanced,
            patch.object(mgr.module_loading, "attempt_load_nodes_from_library"),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
            patch(
                "griptape_nodes.retained_mode.managers.library.registration.LibraryRegistry.generate_new_library",
                return_value=MagicMock(),
            ) as mock_generate,
        ):
            result = await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert result is None
        mock_advanced.assert_called_once()
        assert mock_generate.call_args.kwargs["advanced_library"] is advanced_instance


class TestLegacyWorkerModeIsInertOnFilePathRegistration:
    """A manifest asking for worker mode loads, and its nodes still execute in process.

    Libraries in the wild declare `suggested_worker_mode: WORKER`. Nothing routes on that any
    more -- `executes_in_worker` follows the manifest's execution dependencies, and this
    manifest declares none. The declaration earns one advisory line and no behavior.
    """

    def _worker_mode_schema(self) -> MagicMock:
        schema = MagicMock()
        schema.name = "worker_mode_lib"
        schema.metadata.library_version = "1.0.0"
        schema.metadata.declarations = [SuggestedWorkerMode(mode=WorkerMode.WORKER)]
        schema.metadata.dependencies = None
        return schema

    def _request(self) -> RegisterLibraryFromFileRequest:
        return RegisterLibraryFromFileRequest(file_path="/mock.json", perform_discovery_if_not_found=False)

    @pytest.mark.asyncio
    async def test_an_existing_library_info_is_updated_in_place(self, engine: Engine) -> None:
        mgr = engine.library_manager
        lib_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.DISCOVERED,
            library_path="/mock.json",
            is_sandbox=False,
            library_name=None,
            fitness=LibraryManager.LibraryFitness.NOT_EVALUATED,
        )

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(self._worker_mode_schema()),
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            result = await mgr.registration._establish_register_library_prerequisites(self._request())

        assert isinstance(result, LibraryManager.RegisterLibraryPrerequisites)
        assert result.library_info is lib_info
        assert lib_info.executes_in_worker is False
        assert lib_info.library_name == "worker_mode_lib"
        assert lib_info.lifecycle_state is LibraryManager.LibraryLifecycleState.METADATA_LOADED

    @pytest.mark.asyncio
    async def test_a_new_library_info_is_created_without_worker_execution(self, engine: Engine) -> None:
        """Nothing discovered yet -- the freshly built LibraryInfo carries the resolved value."""
        mgr = engine.library_manager

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(self._worker_mode_schema()),
            ),
            patch.object(mgr, "_library_file_path_to_info", {}),
        ):
            result = await mgr.registration._establish_register_library_prerequisites(self._request())

        assert isinstance(result, LibraryManager.RegisterLibraryPrerequisites)
        assert result.library_info.executes_in_worker is False
        assert result.library_info.lifecycle_state is LibraryManager.LibraryLifecycleState.METADATA_LOADED

    @pytest.mark.asyncio
    async def test_the_declaration_is_advised_on_exactly_once(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One line per library load. A per-attempt log is how this turns into startup noise."""
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(self._worker_mode_schema()),
            ),
            patch.object(mgr, "_library_file_path_to_info", {}),
        ):
            await mgr.registration._establish_register_library_prerequisites(self._request())

        advisories = [r for r in caplog.records if "legacy worker mode" in r.getMessage()]
        assert len(advisories) == 1
        assert "worker_mode_lib" in advisories[0].getMessage()
        assert "pip_dependencies_exec" in advisories[0].getMessage()

    @pytest.mark.asyncio
    async def test_a_library_with_no_worker_declaration_is_not_advised_on(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The advisory must read the manifest, not fire for every library that loads."""
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")
        schema = self._worker_mode_schema()
        schema.metadata.declarations = []

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr, "_library_file_path_to_info", {}),
        ):
            result = await mgr.registration._establish_register_library_prerequisites(self._request())

        assert isinstance(result, LibraryManager.RegisterLibraryPrerequisites)
        assert result.library_info.executes_in_worker is False
        assert [r for r in caplog.records if "legacy worker mode" in r.getMessage()] == []

    @pytest.mark.asyncio
    async def test_a_library_that_took_the_advice_is_not_advised_on(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Declaring execution dependencies silences it, even alongside the legacy declaration.

        That pairing is the state an author lands in the moment they take the advice, and the
        engine goes on accepting the declaration. Advising there would make the line
        unsilenceable by doing the right thing.
        """
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")
        schema = self._worker_mode_schema()
        schema.metadata.dependencies = MagicMock(pip_dependencies_exec=["torch"])

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr, "_library_file_path_to_info", {}),
        ):
            result = await mgr.registration._establish_register_library_prerequisites(self._request())

        assert isinstance(result, LibraryManager.RegisterLibraryPrerequisites)
        assert result.library_info.executes_in_worker is True
        assert [r for r in caplog.records if "legacy worker mode" in r.getMessage()] == []

    @pytest.mark.asyncio
    async def test_a_worker_does_not_advise_on_the_declaration(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A worker discovers every configured library, so advising there multiplies the line.

        It is also the wrong process to be giving the advice from, being the one already
        executing nodes for libraries that did declare execution dependencies.
        """
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(self._worker_mode_schema()),
            ),
            patch.object(mgr, "_library_file_path_to_info", {}),
            patch.object(mgr, "_is_worker", True),
        ):
            await mgr.registration._establish_register_library_prerequisites(self._request())

        assert [r for r in caplog.records if "legacy worker mode" in r.getMessage()] == []

    @pytest.mark.asyncio
    async def test_a_config_only_worker_override_is_advised_on(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The shape the GUI's Shared/Isolated dropdown wrote, so the common one in the field.

        The manifest says nothing; the request lives entirely in the user's config, and it is
        the one arm whose regression is a silently dropped advisory rather than a crash.
        """
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")
        schema = self._worker_mode_schema()
        schema.metadata.declarations = []
        lib_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.DISCOVERED,
            library_path="/mock.json",
            is_sandbox=False,
            library_name=None,
            fitness=LibraryManager.LibraryFitness.NOT_EVALUATED,
            registered_path="/mock.json",
        )
        entries = [{"path": "/mock.json", "worker_mode_override": "WORKER"}]

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
            patch.object(
                engine.config_manager,
                "get_config_value",
                side_effect=lambda key, **_kwargs: entries if key == LIBRARIES_TO_REGISTER_KEY else None,
            ),
        ):
            await mgr.registration._establish_register_library_prerequisites(self._request())

        advisories = [r for r in caplog.records if "legacy worker mode" in r.getMessage()]
        assert len(advisories) == 1

    @pytest.mark.asyncio
    async def test_an_explicit_orchestrator_override_is_not_advised_on(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """That override outranked the manifest under legacy worker mode, so nothing changed here.

        The library already ran in process, and the advice is to go change a setting whose
        value is already the outcome it recommends.
        """
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")
        lib_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.DISCOVERED,
            library_path="/mock.json",
            is_sandbox=False,
            library_name=None,
            fitness=LibraryManager.LibraryFitness.NOT_EVALUATED,
            registered_path="/mock.json",
        )
        entries = [{"path": "/mock.json", "worker_mode_override": "ORCHESTRATOR"}]

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=_metadata_success(self._worker_mode_schema()),
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
            patch.object(
                engine.config_manager,
                "get_config_value",
                side_effect=lambda key, **_kwargs: entries if key == LIBRARIES_TO_REGISTER_KEY else None,
            ),
        ):
            await mgr.registration._establish_register_library_prerequisites(self._request())

        assert [r for r in caplog.records if "legacy worker mode" in r.getMessage()] == []

    @pytest.mark.asyncio
    async def test_a_manifest_fixed_after_discovery_is_advised_on(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A manifest that failed at discovery leaves a DISCOVERED record for the lifecycle to load."""
        mgr = engine.library_manager
        caplog.set_level(logging.INFO, logger="griptape_nodes")
        lib_info = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.DISCOVERED,
            library_path="/mock.json",
            is_sandbox=False,
            library_name=None,
            fitness=LibraryManager.LibraryFitness.NOT_EVALUATED,
        )

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                side_effect=[_metadata_success(self._worker_mode_schema()), _METADATA_STOP],
            ),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=self._request(),
            )

        advisories = [r for r in caplog.records if "legacy worker mode" in r.getMessage()]
        assert len(advisories) == 1


class TestPipInstallFailureIsRecordedOnTheLibrary:
    """A failed dependency install must leave an account of itself on the LibraryInfo.

    Until this was wired, a pip failure recorded nothing: the resolver's complaint went to a log
    line and the library itself reported no problem at all. Anything that later asked the
    library what was wrong with it -- the settings panel, or a worker explaining why it cannot
    run a node -- had nothing to report.
    """

    @pytest.mark.asyncio
    async def test_a_failed_install_records_a_dependency_installation_problem(self, engine: Engine) -> None:
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock([])

        failure = InstallLibraryDependenciesResultFailure(
            result_details="No solution found when resolving dependencies: nonexistent-package"
        )
        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=failure),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        install_problems = [p for p in lib_info.problems if isinstance(p, DependencyInstallationFailedProblem)]
        assert len(install_problems) == 1
        assert "nonexistent-package" in install_problems[0].error_details
        # Readable by the collator the settings panel and the worker both go through.
        collated = mgr.catalog.collate_problems_for_lib_info(lib_info)
        assert collated is not None
        assert "nonexistent-package" in collated

    @pytest.mark.asyncio
    async def test_a_failed_install_is_not_reported_as_a_missing_library_dependency(self, engine: Engine) -> None:
        """The two are different failures and must not be conflated.

        LibraryDependencyProblem means another griptape LIBRARY could not be fetched. Reusing it
        for a pip failure would misreport the cause, and would silently change what the existing
        dependency tests observe, since they filter problems by exactly that type.
        """
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        schema = _make_schema_mock([])

        with (
            patch.object(mgr.metadata_loading, "read_library_metadata", return_value=_metadata_success(schema)),
            patch.object(mgr.dependencies, "install_library_dependencies_request", return_value=_INSTALL_STOP),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert not [p for p in lib_info.problems if isinstance(p, LibraryDependencyProblem)]


class TestExecutionEnvironmentResolvesBothSets:
    """`.venv-exec` is resolved over the edit-time set AND the heavy one, in one resolution.

    Resolved apart, uv can pick a different version of anything the two share -- numpy declared as
    an edit-time dependency and numpy pulled in by torch -- and the worker would then run against
    one version while the orchestrator built the node against another.
    """

    def _orchestrator_schema(self, mgr: LibraryManager, exec_deps: list[str]) -> MagicMock:
        """An orchestrator registering `test_lib`, which declares `exec_deps` as its heavy set."""
        schema = MagicMock()
        schema.name = "test_lib"
        schema.metadata.library_version = "1.0.0"
        schema.metadata.dependencies.pip_dependencies = ["fakeedit", "numpy"]
        schema.metadata.dependencies.pip_install_flags = ["--no-index"]
        schema.metadata.dependencies.pip_dependencies_exec = exec_deps
        schema.metadata.declarations = []
        mgr._is_worker = False
        mgr._library_file_path_to_info["/mock.json"] = _make_lib_info()
        return schema

    def _metadata_result(self, schema: MagicMock) -> LoadLibraryMetadataFromFileResultSuccess:
        return LoadLibraryMetadataFromFileResultSuccess(
            library_schema=schema,
            file_path="/mock.json",
            git_remote=None,
            git_ref=None,
            enabled=True,
            is_registered=False,
            result_details=ResultDetails(message="OK", level=20),
        )

    @pytest.mark.asyncio
    async def test_the_execution_install_receives_the_union_of_both_sets(self, engine: Engine) -> None:
        mgr = engine.library_manager
        schema = self._orchestrator_schema(mgr, ["faketorch"])

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=self._metadata_result(schema),
            ),
            patch.object(mgr.dependencies, "_this_process_owns_the_edit_venv", return_value=False),
            patch.object(mgr.dependencies, "_install_dependency_set", new=AsyncMock(return_value=None)) as install,
        ):
            await mgr.dependencies.install_library_dependencies_request(
                InstallLibraryDependenciesRequest(library_file_path="/mock.json")
            )

        assert install.await_args is not None
        kwargs = install.await_args.kwargs
        assert kwargs["pip_dependencies"] == ["fakeedit", "numpy", "faketorch"]
        # Targets the execution venv, not the edit-time one the orchestrator imports from.
        assert kwargs["execution"] is True

    @pytest.mark.asyncio
    async def test_a_failed_build_records_the_reason(self, engine: Engine) -> None:
        """The build is awaited now, so a failure is recorded before registration returns.

        Nothing waits on an event any more; the spawn refusal reads the recorded reason instead.
        """
        mgr = engine.library_manager
        schema = self._orchestrator_schema(mgr, ["faketorch"])

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                return_value=self._metadata_result(schema),
            ),
            patch.object(mgr.dependencies, "_this_process_owns_the_edit_venv", return_value=False),
            patch.object(
                mgr.dependencies,
                "_install_dependency_set",
                new=AsyncMock(side_effect=DependencyInstallError("no solution found")),
            ),
        ):
            await mgr.dependencies.install_library_dependencies_request(
                InstallLibraryDependenciesRequest(library_file_path="/mock.json")
            )

        # Read by the spawn refusal, and deliberately not execution_unavailable_reason, which
        # _start_workers clears before every attempt.
        reason = mgr.environment.execution_env_failure_reason("test_lib")
        assert reason is not None
        assert "no solution found" in reason


class TestTheOrchestratorOwnsTheEditVenv:
    """Exactly one process may write `<library>/.venv`, and it is the orchestrator.

    Every library loads there, so the orchestrator builds that venv and keeps it on its own
    sys.path for the session. A worker touching it risks concurrent `uv pip install` runs at one
    target, and the corrupt-install recovery path rmtrees the directory outright.
    """

    def test_the_orchestrator_owns_the_edit_venv_for_an_exec_deps_library(self, engine: Engine) -> None:
        mgr = engine.library_manager
        mgr._is_worker = False
        mgr._library_file_path_to_info["/mock.json"] = _make_lib_info()

        assert mgr.dependencies._this_process_owns_the_edit_venv("/mock.json") is True

    def test_a_worker_refuses_a_library_it_has_no_record_of(self, engine: Engine) -> None:
        """Guessing wrong re-opens the double-writer hazard, so an unknown library is refused."""
        mgr = engine.library_manager
        mgr._is_worker = True
        mgr._library_file_path_to_info.pop("/mock.json", None)

        assert mgr.dependencies._this_process_owns_the_edit_venv("/mock.json") is False


class TestTheInstallMessageDescribesWhatHappened:
    """The execution build is awaited, so the message can report an outcome rather than a plan."""

    def test_a_finished_build_is_reported_as_installed(self) -> None:
        details = describe_dependency_install(
            "test_lib",
            DependencyInstallCounts(declared_edit=1, declared_exec=2, installed_edit=1, installed_exec=2),
            None,
        )

        assert "Installed 1 edit-time and 2 execution dependencies" in details
        assert "background" not in details

    def test_a_failed_build_reports_the_failure(self) -> None:
        """Without this the message fell through and promised the heavy set was still coming."""
        details = describe_dependency_install(
            "test_lib",
            DependencyInstallCounts(declared_edit=1, declared_exec=2, installed_edit=1, installed_exec=0),
            "its execution dependencies could not be installed (no solution found).",
        )

        assert "could not be installed" in details
        assert "belong to the execution environment" not in details

    def test_an_environment_someone_else_builds_says_so(self) -> None:
        details = describe_dependency_install(
            "test_lib",
            DependencyInstallCounts(declared_edit=1, declared_exec=2, installed_edit=1, installed_exec=0),
            None,
        )

        assert "belong to the execution environment the orchestrator builds" in details


class TestTheExecutionEnvironmentKeepsPrecedenceInAWorker:
    """`.venv-exec` arrives as PYTHONPATH, which any later `sys.path.insert(0, ...)` overtakes.

    It is the environment resolved over BOTH dependency sets, so for a package in both it holds the
    only version one resolver agreed on -- the edit-time install resolved `pip_dependencies` alone,
    and adding a heavy pin is exactly what makes the combined resolver choose differently. Splicing
    the edit-time directory in front of it would run `process()` against the version the execution
    resolver rejected.
    """

    def _library_with_both_venvs(self, mgr: LibraryManager, tmp_path: Path) -> str:
        """Build `.venv` and `.venv-exec` on disk for a library, and return the exec site-packages."""
        library_json = tmp_path / "lib" / "library.json"
        library_json.parent.mkdir(parents=True)
        library_json.write_text("{}")
        info = _make_lib_info()
        info.library_path = str(library_json)
        mgr._library_file_path_to_info[str(library_json)] = info
        for execution in (False, True):
            venv = mgr.environment.get_library_venv_path("test_lib", str(library_json), execution=execution)
            site_packages = Path(sysconfig.get_path("purelib", vars={"base": str(venv), "platbase": str(venv)}))
            site_packages.mkdir(parents=True, exist_ok=True)
        exec_site_packages = mgr.environment.execution_site_packages("test_lib")
        assert exec_site_packages is not None, "guard: the fixture must build a usable .venv-exec"
        return exec_site_packages

    @pytest.mark.asyncio
    async def test_the_edit_venv_is_not_spliced_ahead_of_it(
        self, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = engine.library_manager
        exec_site_packages = self._library_with_both_venvs(mgr, tmp_path)
        info = mgr.get_library_info_by_library_name("test_lib")
        assert info is not None
        # Stands in for PYTHONPATH, which the engine sets before the worker imports anything.
        monkeypatch.setattr(sys, "path", [exec_site_packages, *sys.path])

        await mgr.environment._add_library_edit_venv_to_sys_path("test_lib", info.library_path)

        assert sys.path[0] == exec_site_packages

    @pytest.mark.asyncio
    async def test_the_edit_venv_is_spliced_when_the_execution_one_is_not_on_the_path(
        self, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A library this worker was not spawned for, and every in-process library, still needs it."""
        mgr = engine.library_manager
        self._library_with_both_venvs(mgr, tmp_path)
        info = mgr.get_library_info_by_library_name("test_lib")
        assert info is not None
        monkeypatch.setattr(sys, "path", list(sys.path))

        await mgr.environment._add_library_edit_venv_to_sys_path("test_lib", info.library_path)

        assert "\\.venv-exec" not in sys.path[0]
        assert ".venv" in sys.path[0]


class TestEveryLibraryInstallIsConstrainedToVersionsTheEngineCanImport:
    """Every install into a library environment carries the engine's own versions as floors.

    Both library environments precede the engine's own on the import path, so a package resolves at
    or above the engine's version wherever the library's own requirements leave room for it.
    """

    def _capture_constraints(self, seen: dict[str, str]) -> Callable[..., Awaitable[MagicMock]]:
        """Read the constraint file while it exists: it is deleted when the install returns."""

        async def fake_subprocess_run(args: list[str], **_: object) -> MagicMock:
            constraint_file = anyio.Path(args[args.index("--constraint") + 1])
            seen["contents"] = await constraint_file.read_text()
            return MagicMock(returncode=0)

        return fake_subprocess_run

    @pytest.mark.asyncio
    async def test_the_dependency_install_carries_the_floors(self, engine: Engine, tmp_path: Path) -> None:
        """Covers the edit-time and execution installs, and both of the recovery retries."""
        seen: dict[str, str] = {}

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("griptape>=1.13.0", "pydantic>=2.13.5"),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._capture_constraints(seen),
            ),
        ):
            await engine.library_manager.dependencies._run_uv_pip_install(
                tmp_path / "python", ["torch"], [], capture_output=True
            )

        assert seen["contents"] == "griptape>=1.13.0\npydantic>=2.13.5\n"

    @pytest.mark.asyncio
    async def test_the_requirement_specifier_install_carries_them_too(self, engine: Engine, tmp_path: Path) -> None:
        """A library installed by specifier gets an environment too, so it is floored as well."""
        seen: dict[str, str] = {}
        venv_init = MagicMock(python_path=tmp_path / "python", reused=False)

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("griptape>=1.13.0",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._capture_constraints(seen),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.registration.OSManager.check_available_disk_space",
                return_value=True,
            ),
            patch("griptape_nodes.retained_mode.managers.library.registration.files"),
            patch.object(engine.library_manager.environment, "init_library_venv", AsyncMock(return_value=venv_init)),
            patch.object(engine.library_manager.environment, "can_write_to_venv_location", return_value=True),
            patch.object(engine, "ahandle_request", AsyncMock(return_value=MagicMock())),
        ):
            await engine.library_manager.registration.register_library_from_requirement_specifier_request(
                RegisterLibraryFromRequirementSpecifierRequest(requirement_specifier="some-lib")
            )

        assert seen["contents"] == "griptape>=1.13.0\n"


class TestALibraryThatCannotMeetTheFloorsStillInstalls:
    """A library needing an older copy of something the engine has is installed anyway.

    Its author may have pinned that version for a reason, and the artist installing it cannot read
    a resolver conflict, let alone act on one. So the floors are dropped and the shadowing is
    reported against the library instead, which leaves them a library that works.
    """

    def _fails_only_under_the_floors(self, calls: list[list[str]]) -> Callable[..., Awaitable[MagicMock]]:
        async def fake_subprocess_run(args: list[str], **_: object) -> MagicMock:
            calls.append(args)
            if "--constraint" in args:
                raise subprocess.CalledProcessError(1, args, stderr="No solution found")
            return MagicMock(returncode=0)

        return fake_subprocess_run

    @pytest.mark.asyncio
    async def test_the_install_runs_again_without_the_floors(self, engine: Engine, tmp_path: Path) -> None:
        calls: list[list[str]] = []
        expected_uv_runs = 2

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("numpy>=2.3.4",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._fails_only_under_the_floors(calls),
            ),
        ):
            await engine.library_manager.dependencies._run_uv_pip_install(
                tmp_path / "python", ["numpy<2"], [], capture_output=True
            )

        assert len(calls) == expected_uv_runs
        assert "--constraint" not in calls[1]
        assert "numpy<2" in calls[1]

    @pytest.mark.asyncio
    async def test_the_debug_log_carries_the_resolver_reason(
        self, engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The debug log keeps uv's explanation of which requirement conflicted."""
        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("numpy>=2.3.4",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._fails_only_under_the_floors([]),
            ),
            caplog.at_level(logging.DEBUG, logger="griptape_nodes"),
        ):
            await engine.library_manager.dependencies._run_uv_pip_install(
                tmp_path / "python", ["numpy<2"], [], capture_output=True
            )

        assert "No solution found" in caplog.text

    @pytest.mark.asyncio
    async def test_a_requirement_specifier_install_is_not_refused_over_the_floors(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        """Installing a library by specifier makes the same promise as installing its dependencies."""
        calls: list[list[str]] = []
        venv_init = MagicMock(python_path=tmp_path / "python", reused=False)

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("griptape>=1.13.0",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._fails_only_under_the_floors(calls),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.registration.OSManager.check_available_disk_space",
                return_value=True,
            ),
            patch("griptape_nodes.retained_mode.managers.library.registration.files"),
            patch.object(engine.library_manager.environment, "init_library_venv", AsyncMock(return_value=venv_init)),
            patch.object(engine.library_manager.environment, "can_write_to_venv_location", return_value=True),
            patch.object(engine, "ahandle_request", AsyncMock(return_value=MagicMock())),
        ):
            result = await engine.library_manager.registration.register_library_from_requirement_specifier_request(
                RegisterLibraryFromRequirementSpecifierRequest(requirement_specifier="some-lib==1.0.0")
            )

        assert isinstance(result, RegisterLibraryFromRequirementSpecifierResultSuccess)
        assert "--constraint" not in calls[1]
        assert "some-lib==1.0.0" in calls[1]

    @pytest.mark.asyncio
    async def test_the_venv_is_not_rebuilt_when_the_floors_are_what_failed(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        """The recovery ladder reads a failed install as a corrupt environment and deletes it.

        A developer's `.venv` is their own, so a conflict the engine introduced must never be what
        destroys it. This holds only because the retry happens below that ladder.
        """
        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("numpy>=2.3.4",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run",
                side_effect=self._fails_only_under_the_floors([]),
            ),
            patch.object(engine.library_manager.dependencies, "_reset_and_init_library_venv", AsyncMock()) as rebuild,
        ):
            await engine.library_manager.dependencies._install_deps_with_recovery(
                venv_path=tmp_path / ".venv",
                library_venv_python_path=tmp_path / "python",
                pip_dependencies=["numpy<2"],
                pip_install_flags=[],
                capture_output=True,
            )

        rebuild.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_install_that_fails_without_them_too_reports_its_own_failure(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        """A bad package name must read as one, not as a version conflict nobody asked for."""

        async def always_fails(args: list[str], **_: object) -> MagicMock:
            raise subprocess.CalledProcessError(
                1, args, stderr="under the floors" if "--constraint" in args else "nonexistent-package"
            )

        with (
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.engine_package_floors",
                return_value=("numpy>=2.3.4",),
            ),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.subprocess_run", side_effect=always_fails
            ),
            pytest.raises(subprocess.CalledProcessError) as install_error,
        ):
            await engine.library_manager.dependencies._run_uv_pip_install(
                tmp_path / "python", ["nonexistent-package"], [], capture_output=True
            )

        assert install_error.value.stderr == "nonexistent-package"


class TestShadowedComponentsAreRecordedOnTheLibrary:
    """What a library supplies older than the engine is reported against that library.

    Nothing else connects the two: the failure it causes surfaces as an import error or a
    TypeError somewhere else entirely, in engine code the artist never installed.
    """

    def _metadata_until_the_install_is_done(self, lib_info: LibraryManager.LibraryInfo) -> Callable[..., object]:
        """Let the lifecycle reach the install, then stop it before the load step."""
        schema = _make_schema_mock([])

        def metadata_result(*_: object, **__: object) -> object:
            if lib_info.lifecycle_state == LibraryManager.LibraryLifecycleState.EVALUATED:
                return _metadata_success(schema)
            return _METADATA_STOP

        return metadata_result

    @pytest.mark.asyncio
    async def test_an_older_component_becomes_a_problem_on_the_library(self, engine: Engine) -> None:
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        shadowed = [ShadowedPackage(name="numpy", library_version="1.26.4", engine_version="2.3.4")]

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                self._metadata_until_the_install_is_done(lib_info),
            ),
            patch.object(
                mgr.dependencies, "install_library_dependencies_request", AsyncMock(return_value=_INSTALL_DONE)
            ),
            patch.object(mgr.dependencies, "shadowed_engine_packages", AsyncMock(return_value=shadowed)),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        problems = [p for p in lib_info.problems if isinstance(p, ShadowedEnginePackagesProblem)]
        assert len(problems) == 1
        assert problems[0].packages == shadowed
        # Named in the message the settings panel shows, with both versions.
        collated = mgr.catalog.collate_problems_for_lib_info(lib_info)
        assert collated is not None
        assert "numpy 1.26.4 instead of 2.3.4" in collated

    @pytest.mark.asyncio
    async def test_a_library_that_shadows_nothing_gets_no_problem(self, engine: Engine) -> None:
        mgr = engine.library_manager
        lib_info = _make_lib_info()

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                self._metadata_until_the_install_is_done(lib_info),
            ),
            patch.object(
                mgr.dependencies, "install_library_dependencies_request", AsyncMock(return_value=_INSTALL_DONE)
            ),
            patch.object(mgr.dependencies, "shadowed_engine_packages", AsyncMock(return_value=[])),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        assert not [p for p in lib_info.problems if isinstance(p, ShadowedEnginePackagesProblem)]

    @pytest.mark.asyncio
    async def test_both_environments_of_a_library_are_read(self, engine: Engine, tmp_path: Path) -> None:
        """A site-packages path derived wrongly reports nothing, which reads as a clean library."""
        mgr = engine.library_manager
        library_json = tmp_path / "lib" / "library.json"
        library_json.parent.mkdir(parents=True)
        library_json.write_text("{}")
        for execution, version in ((False, "1.9.4"), (True, "1.12.0")):
            venv = mgr.environment.get_library_venv_path("test_lib", str(library_json), execution=execution)
            site_packages = Path(sysconfig.get_path("purelib", vars={"base": str(venv), "platbase": str(venv)}))
            dist_info = site_packages / f"griptape-{version}.dist-info"
            dist_info.mkdir(parents=True)
            (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: griptape\nVersion: {version}\n")

        with patch("griptape_nodes.utils.version_utils.engine_package_versions", return_value={"griptape": "1.13.0"}):
            shadowed = await mgr.dependencies.shadowed_engine_packages("test_lib", str(library_json))

        assert shadowed == [ShadowedPackage(name="griptape", library_version="1.9.4", engine_version="1.13.0")]

    @pytest.mark.asyncio
    async def test_the_execution_environment_alone_is_enough_to_report(self, engine: Engine, tmp_path: Path) -> None:
        """The execution venv is the half a worker imports, and the half with no workaround."""
        mgr = engine.library_manager
        library_json = tmp_path / "lib" / "library.json"
        library_json.parent.mkdir(parents=True)
        library_json.write_text("{}")
        venv = mgr.environment.get_library_venv_path("test_lib", str(library_json), execution=True)
        site_packages = Path(sysconfig.get_path("purelib", vars={"base": str(venv), "platbase": str(venv)}))
        dist_info = site_packages / "griptape-1.9.4.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: griptape\nVersion: 1.9.4\n")

        with patch("griptape_nodes.utils.version_utils.engine_package_versions", return_value={"griptape": "1.13.0"}):
            shadowed = await mgr.dependencies.shadowed_engine_packages("test_lib", str(library_json))

        assert shadowed == [ShadowedPackage(name="griptape", library_version="1.9.4", engine_version="1.13.0")]

    @pytest.mark.asyncio
    async def test_a_reload_replaces_the_problem_rather_than_stacking_one(self, engine: Engine) -> None:
        """The LibraryInfo survives a reload, so a second load must replace rather than append."""
        mgr = engine.library_manager
        lib_info = _make_lib_info()
        stale = ShadowedPackage(name="numpy", library_version="1.26.4", engine_version="2.3.4")
        lib_info.problems.append(ShadowedEnginePackagesProblem(packages=[stale]))
        current = [ShadowedPackage(name="numpy", library_version="2.0.1", engine_version="2.3.4")]

        with (
            patch.object(
                mgr.metadata_loading,
                "read_library_metadata",
                self._metadata_until_the_install_is_done(lib_info),
            ),
            patch.object(
                mgr.dependencies, "install_library_dependencies_request", AsyncMock(return_value=_INSTALL_DONE)
            ),
            patch.object(mgr.dependencies, "shadowed_engine_packages", AsyncMock(return_value=current)),
            patch.object(mgr, "_library_file_path_to_info", {"/mock.json": lib_info}),
        ):
            await mgr.registration._progress_library_through_lifecycle(
                library_info=lib_info,
                file_path="/mock.json",
                request=RegisterLibraryFromFileRequest(file_path="/mock.json"),
            )

        problems = [p for p in lib_info.problems if isinstance(p, ShadowedEnginePackagesProblem)]
        assert len(problems) == 1
        assert problems[0].packages == current


class TestAReadOnlyEnvironmentFolder:
    """A library in a read-only folder loads when its environment already exists and needs nothing.

    Nothing is written to a reused environment with no dependencies, or one that already holds every
    dependency, so checking whether its folder is writable only refuses a library that works. One
    that still has something to install fails with a message that names the folder and the setting
    that moves it.
    """

    async def _install(
        self,
        engine: Engine,
        tmp_path: Path,
        *,
        reused: bool,
        pip_dependencies: list[str],
        already_satisfied: bool = False,
    ) -> MagicMock:
        """Run the edit-time install against an unwritable folder; return the mocked uv install."""
        venv_init = MagicMock(python_path=tmp_path / ".venv" / "bin" / "python", reused=reused)
        environment = engine.library_manager.environment
        dependencies = engine.library_manager.dependencies
        uv_install = AsyncMock()

        with (
            patch.object(environment, "get_library_venv_path", return_value=tmp_path / ".venv"),
            patch.object(environment, "init_library_venv", AsyncMock(return_value=venv_init)),
            patch.object(environment, "can_write_to_venv_location", return_value=False),
            patch(
                "griptape_nodes.retained_mode.managers.library.dependencies.OSManager.check_available_disk_space",
                return_value=True,
            ),
            patch.object(dependencies, "_install_deps_with_recovery", uv_install),
            patch.object(dependencies, "_run_uv_pip_install", uv_install),
            patch.object(dependencies, "_requirements_already_satisfied", AsyncMock(return_value=already_satisfied)),
        ):
            await dependencies._install_dependency_set(
                library_name="read_only_lib",
                library_file_path=str(tmp_path / "griptape_nodes_library.json"),
                pip_dependencies=pip_dependencies,
                pip_install_flags=[],
                execution=False,
            )
        return uv_install

    @pytest.mark.asyncio
    async def test_a_reused_environment_with_nothing_to_install_loads(self, engine: Engine, tmp_path: Path) -> None:
        uv_install = await self._install(engine, tmp_path, reused=True, pip_dependencies=[])

        uv_install.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_reused_environment_that_already_has_its_dependencies_loads(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        uv_install = await self._install(
            engine, tmp_path, reused=True, pip_dependencies=["numpy"], already_satisfied=True
        )

        uv_install.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_reused_environment_missing_dependencies_names_the_setting(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        with pytest.raises(DependencyInstallError) as exc_info:
            await self._install(engine, tmp_path, reused=True, pip_dependencies=["numpy"])

        message = str(exc_info.value)
        assert "read-only" in message
        assert "missing some of the packages" in message
        assert "`library.environments_directory`" in message
        assert str(tmp_path / ".venv") in message

    @pytest.mark.asyncio
    async def test_a_new_environment_with_nothing_to_install_is_still_checked(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        with pytest.raises(DependencyInstallError, match="read-only"):
            await self._install(engine, tmp_path, reused=False, pip_dependencies=[])

    @pytest.mark.asyncio
    async def test_uv_reports_installed_requirements_as_satisfied(self, engine: Engine) -> None:
        # pytest is installed in the environment running these tests; uv checks it offline.
        satisfied = await engine.library_manager.dependencies._requirements_already_satisfied(
            Path(sys.executable), ["pytest"], []
        )

        assert satisfied

    @pytest.mark.asyncio
    async def test_uv_reports_a_missing_requirement_as_unsatisfied(self, engine: Engine) -> None:
        satisfied = await engine.library_manager.dependencies._requirements_already_satisfied(
            Path(sys.executable), ["griptape-nodes-package-that-does-not-exist"], []
        )

        assert not satisfied
