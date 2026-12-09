"""Tests for explaining an import failure caused by reloading a library mid-session.

Python caches imported modules for the life of the process, so re-registering a library whose node
modules are already in memory cannot replace the code they imported, and only a restart can. The
engine has to say so, because nothing about the raw ImportError suggests it.
"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from griptape_nodes.node_library.library_registry import (
    CategoryDefinition,
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
)
from griptape_nodes.retained_mode.events.base_events import ResultDetails
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultFailure,
    UnloadLibraryFromRegistryRequest,
)
from griptape_nodes.retained_mode.managers.fitness_problems.libraries.node_module_import_problem import (
    NodeModuleImportProblem,
)
from griptape_nodes.retained_mode.managers.library_manager import LibraryManager
from tests.unit.exe_types.mocks import MockNode

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload

LIBRARY_NAME = "Stale Module Test Library"
STABLE_NAMESPACE = "griptape_nodes.node_libraries.stale_module_test_library.some_node"
UPDATED_VALUE = 2


@pytest.fixture(autouse=True)
def _clear_registry() -> Iterator[None]:
    # LibraryRegistry keeps its state in ClassVars, which the singleton reset does not touch.
    LibraryRegistry._clear()
    yield
    LibraryRegistry._clear()


def _register_library(manager: LibraryManager, tmp_path: Path, *, problems: list | None = None) -> None:
    schema = LibrarySchema(
        name=LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="test", description="test", library_version="1.0.0", engine_version="1.0.0", tags=[]
        ),
        categories=[{"Test": CategoryDefinition(title="Test", description="test", color="#000", icon="Folder")}],
        nodes=[],
    )
    LibraryRegistry.generate_new_library(library_data=schema)
    library_file_path = str(tmp_path / "griptape_nodes_library.json")
    manager._library_file_path_to_info[library_file_path] = LibraryManager.LibraryInfo(
        lifecycle_state=LibraryManager.LibraryLifecycleState.LOADED,
        library_path=library_file_path,
        is_sandbox=False,
        library_name=LIBRARY_NAME,
        library_version="1.0.0",
        fitness=LibraryManager.LibraryFitness.GOOD,
        problems=problems if problems is not None else [],
    )


def _pretend_a_node_module_loaded(manager: LibraryManager) -> None:
    """Record what `_register_stable_module_alias` records when a node module actually imports."""
    manager.module_loading._library_to_stable_modules.setdefault(LIBRARY_NAME, set()).add(STABLE_NAMESPACE)


def _import_problem() -> NodeModuleImportProblem:
    return NodeModuleImportProblem(
        class_name="SomeNode",
        file_path="nodes/some_node.py",
        error_message="cannot import name 'added_by_update'",
        root_cause="cannot import name 'added_by_update'",
    )


def _first_detail_message(result: ResultPayload) -> str:
    assert isinstance(result.result_details, ResultDetails)
    return result.result_details.result_details[0].message


def _unload(manager: LibraryManager) -> None:
    result = manager.registration.unload_library_from_registry_request(
        UnloadLibraryFromRegistryRequest(library_name=LIBRARY_NAME)
    )
    assert result.succeeded()


class TestStaleModuleDetection:
    def test_a_library_that_never_loaded_a_module_needs_no_restart(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)

        _unload(manager)

        # Nothing was imported, so re-registering picks the library up cleanly.
        assert manager.catalog._was_reloaded_after_its_modules_were_imported(LIBRARY_NAME) is False
        assert manager.catalog.explain_stale_module_failure(LIBRARY_NAME) is None

    def test_reloading_after_a_module_loaded_is_remembered(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)
        _pretend_a_node_module_loaded(manager)

        _unload(manager)

        assert manager.catalog._was_reloaded_after_its_modules_were_imported(LIBRARY_NAME) is True
        explanation = manager.catalog.explain_stale_module_failure(LIBRARY_NAME)
        assert explanation is not None
        assert "Restart the engine" in explanation
        assert LIBRARY_NAME in explanation

    def test_the_marker_survives_a_successful_re_register(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)
        _pretend_a_node_module_loaded(manager)
        _unload(manager)
        _register_library(manager, tmp_path)

        # Only restarting the process clears cached modules, so re-registering must not clear it.
        assert manager.catalog._was_reloaded_after_its_modules_were_imported(LIBRARY_NAME) is True

    def test_an_untouched_library_is_never_blamed(self, engine: Engine) -> None:
        manager = engine.library_manager

        assert manager.catalog._was_reloaded_after_its_modules_were_imported("Some Other Library") is False
        assert manager.catalog.explain_stale_module_failure("Some Other Library") is None


class TestNodeImportProblemReporting:
    def test_no_problems_recorded(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)

        assert manager.catalog._library_has_node_import_problems(LIBRARY_NAME) is False
        assert manager.catalog.get_library_name_for_node_type("SomeNode") is None

    def test_import_problems_are_found_and_attributed(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(
            manager,
            tmp_path,
            problems=[_import_problem()],
        )

        assert manager.catalog._library_has_node_import_problems(LIBRARY_NAME) is True
        # A node type whose module failed to import registers nowhere, so the recorded failure is
        # the only thing that can name its library.
        assert manager.catalog.get_library_name_for_node_type("SomeNode") == LIBRARY_NAME
        assert manager.catalog.get_library_name_for_node_type("UnrelatedNode") is None


class TestReloadResultsReportRestart:
    """Every path that reloads a library in place has to report the restart, not just updates."""

    def test_a_clean_reload_reports_no_restart(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)
        _pretend_a_node_module_loaded(manager)
        _unload(manager)
        _register_library(manager, tmp_path)

        # The library was reloaded after importing, but its nodes took the new code, so the artist
        # has nothing to do.
        assert manager.catalog.explain_restart_after_reload(LIBRARY_NAME) is None

        update_result = manager.git_operations._build_library_update_result(
            library_name=LIBRARY_NAME, old_version="1.0.0", new_version="2.0.0"
        )
        assert update_result.restart_required is False

        switch_result = manager.git_operations._build_library_ref_switch_result(
            library_name=LIBRARY_NAME, old_ref="main", new_ref="dev", old_version="1.0.0", new_version="2.0.0"
        )
        assert switch_result.restart_required is False

    def test_a_stale_reload_reports_a_restart_for_updates_and_ref_switches(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path)
        _pretend_a_node_module_loaded(manager)
        _unload(manager)
        _register_library(manager, tmp_path, problems=[_import_problem()])

        update_result = manager.git_operations._build_library_update_result(
            library_name=LIBRARY_NAME, old_version="1.0.0", new_version="2.0.0"
        )
        assert update_result.restart_required is True
        assert "Restart the engine" in _first_detail_message(update_result)

        # Switching a branch or tag reloads through the same path, so it owes the artist the same
        # explanation.
        switch_result = manager.git_operations._build_library_ref_switch_result(
            library_name=LIBRARY_NAME, old_ref="main", new_ref="dev", old_version="1.0.0", new_version="2.0.0"
        )
        assert switch_result.restart_required is True
        assert "Restart the engine" in _first_detail_message(switch_result)
        assert switch_result.new_ref == "dev"

    def test_an_import_failure_without_a_reload_asks_for_no_restart(self, engine: Engine, tmp_path: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, tmp_path, problems=[_import_problem()])

        # The library is simply broken: it was never reloaded on top of imported modules, so a
        # restart would change nothing.
        assert manager.catalog.explain_restart_after_reload(LIBRARY_NAME) is None
        assert (
            manager.git_operations._build_library_update_result(
                library_name=LIBRARY_NAME, old_version="1.0.0", new_version="2.0.0"
            ).restart_required
            is False
        )


class TestRegisteringEvictsLibraryPackages:
    """Registering drops the packages in a library's directory, so the load imports their current code."""

    @pytest.fixture
    def library_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
        (tmp_path / "stale_test_helpers").mkdir()
        (tmp_path / "stale_test_helpers" / "__init__.py").write_text("")
        (tmp_path / "stale_test_helpers" / "utils.py").write_text("VALUE = 1\n")
        (tmp_path / "stale_test_helper_module.py").write_text("VALUE = 1\n")
        site_packages = tmp_path / ".venv" / "lib" / "site-packages"
        (site_packages / "stale_test_dependency").mkdir(parents=True)
        (site_packages / "stale_test_dependency" / "__init__.py").write_text("")

        # The order registration leaves them in: the library's venv ahead of its directory.
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.syspath_prepend(str(site_packages))
        yield tmp_path
        for module_name in list(sys.modules):
            if module_name.startswith(("stale_test_helpers", "stale_test_helper_module", "stale_test_dependency")):
                del sys.modules[module_name]

    @staticmethod
    async def _register_from_file(manager: LibraryManager, library_dir: Path) -> None:
        """Register a library whose earlier load failed, stopping where its node files would execute."""
        library_file_path = str(library_dir / "griptape_nodes_library.json")
        manager._library_file_path_to_info[library_file_path] = LibraryManager.LibraryInfo(
            lifecycle_state=LibraryManager.LibraryLifecycleState.FAILURE,
            library_path=library_file_path,
            is_sandbox=False,
            library_name=LIBRARY_NAME,
            fitness=LibraryManager.LibraryFitness.UNUSABLE,
        )
        with patch.object(
            manager.registration,
            "_progress_library_through_lifecycle",
            AsyncMock(return_value=RegisterLibraryFromFileResultFailure(result_details="stopped by the test")),
        ):
            await manager.registration.register_library_from_file_request(
                RegisterLibraryFromFileRequest(file_path=library_file_path)
            )

    @pytest.mark.asyncio
    async def test_helpers_are_evicted_and_dependencies_kept(self, engine: Engine, library_dir: Path) -> None:
        importlib.import_module("stale_test_helpers.utils")
        importlib.import_module("stale_test_helper_module")
        importlib.import_module("stale_test_dependency")

        await self._register_from_file(engine.library_manager, library_dir)

        assert "stale_test_helpers" not in sys.modules
        assert "stale_test_helpers.utils" not in sys.modules
        assert "stale_test_helper_module" not in sys.modules
        assert "stale_test_dependency" in sys.modules

    @pytest.mark.asyncio
    async def test_registering_picks_up_updated_helpers(self, engine: Engine, library_dir: Path) -> None:
        assert importlib.import_module("stale_test_helpers.utils").VALUE == 1

        (library_dir / "stale_test_helpers" / "utils.py").write_text(
            f"VALUE = {UPDATED_VALUE}\nADDED_BY_UPDATE = True\n"
        )
        await self._register_from_file(engine.library_manager, library_dir)

        updated = importlib.import_module("stale_test_helpers.utils")
        assert updated.VALUE == UPDATED_VALUE
        assert updated.ADDED_BY_UPDATE is True

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("library_dir")
    async def test_packages_of_another_library_are_kept(
        self, engine: Engine, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        importlib.import_module("stale_test_helpers.utils")

        await self._register_from_file(engine.library_manager, tmp_path_factory.mktemp("other_library"))

        assert "stale_test_helpers.utils" in sys.modules

    @pytest.mark.asyncio
    async def test_registering_a_loaded_library_keeps_its_helpers(self, engine: Engine, library_dir: Path) -> None:
        manager = engine.library_manager
        _register_library(manager, library_dir)
        importlib.import_module("stale_test_helpers.utils")

        await manager.registration.register_library_from_file_request(
            RegisterLibraryFromFileRequest(file_path=str(library_dir / "griptape_nodes_library.json"))
        )

        assert "stale_test_helpers.utils" in sys.modules


class TestNodesAcrossARegistration:
    """A workflow stays open across a single-library update, so re-importing would split its nodes from new ones."""

    _ARTIFACT_SOURCE = "class StaleTestArtifact:\n    pass\n"
    _PRODUCER_SOURCE = (
        "from stale_test_helpers.artifacts import StaleTestArtifact\n\ndef produce():\n    return StaleTestArtifact()\n"
    )
    _CONSUMER_SOURCE = (
        "from stale_test_helpers.artifacts import StaleTestArtifact\n"
        "\n"
        "def accepts(value):\n"
        "    return isinstance(value, StaleTestArtifact)\n"
    )

    @pytest.fixture
    def library_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
        (tmp_path / "stale_test_helpers").mkdir()
        (tmp_path / "stale_test_helpers" / "__init__.py").write_text("")
        (tmp_path / "stale_test_helpers" / "artifacts.py").write_text(self._ARTIFACT_SOURCE)
        (tmp_path / "producer_node.py").write_text(self._PRODUCER_SOURCE)
        (tmp_path / "consumer_node.py").write_text(self._CONSUMER_SOURCE)
        monkeypatch.syspath_prepend(str(tmp_path))
        yield tmp_path
        for module_name in list(sys.modules):
            if module_name.startswith("stale_test_helpers"):
                del sys.modules[module_name]

    @staticmethod
    def _open_a_workflow_holding_a_node_of(engine: Engine, library_name: str) -> None:
        engine.context_manager.push_workflow(workflow_name="open_during_update")
        node = MockNode(name="node", metadata={"library": library_name})
        engine.object_manager.add_object_by_name_in(engine.current_workflow(), "node", node)

    @pytest.mark.asyncio
    async def test_helpers_stay_loaded_while_an_open_workflow_holds_nodes_of_the_library(
        self, engine: Engine, library_dir: Path
    ) -> None:
        manager = engine.library_manager
        # A node on the canvas before the update, holding a value it produced.
        producer = manager.module_loading.load_module_from_file(library_dir / "producer_node.py", LIBRARY_NAME)
        value_from_before = producer.produce()
        self._open_a_workflow_holding_a_node_of(engine, LIBRARY_NAME)

        # Update and switch ref re-register the library without clearing the open workflow.
        await TestRegisteringEvictsLibraryPackages._register_from_file(manager, library_dir)

        # A node added after the update, connected to the one from before.
        consumer = manager.module_loading.load_module_from_file(library_dir / "consumer_node.py", LIBRARY_NAME)
        assert consumer.accepts(value_from_before)
        assert "stale_test_helpers.artifacts" in sys.modules

    @pytest.mark.asyncio
    async def test_the_update_asks_for_a_refresh_when_helpers_were_kept(
        self, engine: Engine, library_dir: Path
    ) -> None:
        manager = engine.library_manager
        self._open_a_workflow_holding_a_node_of(engine, LIBRARY_NAME)

        await TestRegisteringEvictsLibraryPackages._register_from_file(manager, library_dir)

        explanation = manager.catalog.explain_restart_after_reload(LIBRARY_NAME)
        assert explanation is not None
        assert "Refresh Libraries" in explanation
        update_result = manager.git_operations._build_library_update_result(
            library_name=LIBRARY_NAME, old_version="1.0.0", new_version="2.0.0"
        )
        assert update_result.restart_required is True
        assert "Refresh Libraries" in _first_detail_message(update_result)
        switch_result = manager.git_operations._build_library_ref_switch_result(
            library_name=LIBRARY_NAME, old_ref="main", new_ref="dev", old_version="1.0.0", new_version="2.0.0"
        )
        assert switch_result.restart_required is True

    @pytest.mark.asyncio
    async def test_helpers_are_evicted_when_the_open_workflow_holds_only_other_libraries_nodes(
        self, engine: Engine, library_dir: Path
    ) -> None:
        manager = engine.library_manager
        importlib.import_module("stale_test_helpers.artifacts")
        self._open_a_workflow_holding_a_node_of(engine, "Some Other Library")

        await TestRegisteringEvictsLibraryPackages._register_from_file(manager, library_dir)

        assert "stale_test_helpers.artifacts" not in sys.modules
        assert manager.catalog.explain_restart_after_reload(LIBRARY_NAME) is None

    @pytest.mark.asyncio
    async def test_a_later_registration_with_no_open_nodes_evicts_and_clears_the_request(
        self, engine: Engine, library_dir: Path
    ) -> None:
        manager = engine.library_manager
        importlib.import_module("stale_test_helpers.artifacts")
        self._open_a_workflow_holding_a_node_of(engine, LIBRARY_NAME)
        await TestRegisteringEvictsLibraryPackages._register_from_file(manager, library_dir)
        assert "stale_test_helpers.artifacts" in sys.modules

        # Refresh Libraries closes the workflow first, then registers again.
        engine.current_workflow().objects.remove("node")
        engine.context_manager.pop_workflow()
        await TestRegisteringEvictsLibraryPackages._register_from_file(manager, library_dir)

        assert "stale_test_helpers.artifacts" not in sys.modules
        assert manager.catalog.explain_restart_after_reload(LIBRARY_NAME) is None
