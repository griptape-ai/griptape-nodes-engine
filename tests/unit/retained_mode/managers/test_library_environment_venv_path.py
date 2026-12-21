"""Where the engine builds a library's virtual environments.

A library installed by package name keeps its environments in the engine data directory. A library
registered by path keeps them beside its manifest when that works, and otherwise under
`library.environments_directory` or the engine data directory's `library_environments` folder.
Writability is patched through `LibraryEnvironment._is_directory_writable`, so these tests do not
depend on `chmod` and run the same on Windows.
"""

from __future__ import annotations

import json
import logging
import os
import platform
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from griptape_nodes.retained_mode.managers.config_manager import ConfigManager
from griptape_nodes.retained_mode.managers.library.environment import (
    FALLBACK_ENVIRONMENTS_DIR_NAME,
    LibraryEnvironment,
)
from griptape_nodes.retained_mode.managers.settings import (
    LIBRARY_ENVIRONMENTS_DIRECTORY_KEY,
    ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR,
)
from griptape_nodes.retained_mode.managers.worker_manager import WorkerManager
from griptape_nodes.utils.uv_utils import venv_python_path

if TYPE_CHECKING:
    from collections.abc import Generator

ENVIRONMENT_MODULE = "griptape_nodes.retained_mode.managers.library.environment"


class _Config:
    """Stands in for the config manager: a mutable settings dict and a workspace."""

    def __init__(self, workspace: Path) -> None:
        self.values: dict[str, Any] = {"minimum_disk_space_gb_libraries": 0, "log_level": "INFO"}
        self.workspace_path = workspace
        self.reads: list[str] = []

    def get_config_value(self, key: str, **_kwargs: Any) -> Any:
        self.reads.append(key)
        return self.values.get(key)


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path) -> Generator[Path, None, None]:
    """Point the engine data directory at a temporary folder for every test here."""
    data = tmp_path / "data"
    with patch(f"{ENVIRONMENT_MODULE}.engine_data_dir", return_value=data):
        yield data


@pytest.fixture
def config(tmp_path: Path) -> _Config:
    """Settings with nothing configured and a workspace of its own."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return _Config(workspace)


@pytest.fixture
def environment(config: _Config) -> LibraryEnvironment:
    """A LibraryEnvironment reading `config`, on a stand-in engine."""
    engine = MagicMock()
    engine.config_manager = config
    return LibraryEnvironment(engine)


def _library(tmp_path: Path, folder: str = "lib") -> Path:
    library_dir = tmp_path / folder
    library_dir.mkdir(parents=True)
    library_file = library_dir / "griptape_nodes_library.json"
    library_file.write_text("{}", encoding="utf-8")
    return library_file


def _make_functional_venv(venv_path: Path) -> None:
    venv_path.mkdir(parents=True)
    (venv_path / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    python = venv_python_path(venv_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")


def _writable(*, writable: bool) -> Any:
    return patch.object(LibraryEnvironment, "_is_directory_writable", return_value=writable)


class TestPackageInstalledLibrary:
    def test_uses_the_engine_data_directory(self, environment: LibraryEnvironment, data_dir: Path) -> None:
        assert environment.get_library_venv_path("My Library") == data_dir / "libraries" / "My_Library" / ".venv"
        assert (
            environment.get_library_venv_path("My Library", execution=True)
            == data_dir / "libraries" / "My_Library" / ".venv-exec"
        )

    def test_ignores_the_environments_directory_setting(
        self, environment: LibraryEnvironment, config: _Config, data_dir: Path, tmp_path: Path
    ) -> None:
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(tmp_path / "envs")

        assert environment.get_library_venv_path("lib") == data_dir / "libraries" / "lib" / ".venv"


class TestEnvironmentsDirectorySetting:
    def test_puts_the_environments_under_the_setting(
        self, environment: LibraryEnvironment, config: _Config, data_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "envs"
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(root)
        library_file = _library(tmp_path)

        with _writable(writable=True):
            edit = environment.get_library_venv_path("lib", str(library_file))
            execution = environment.get_library_venv_path("lib", str(library_file), execution=True)

        assert edit.name == ".venv"
        assert execution.name == ".venv-exec"
        assert edit.parent == execution.parent
        assert edit.parent.parent == root.resolve()
        assert edit.parent.name.startswith("lib-")
        assert not edit.is_relative_to(data_dir)

    def test_wins_over_an_existing_venv_beside_the_library(
        self, environment: LibraryEnvironment, config: _Config, tmp_path: Path
    ) -> None:
        root = tmp_path / "envs"
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(root)
        library_file = _library(tmp_path)
        _make_functional_venv(library_file.parent / ".venv")

        with _writable(writable=True):
            venv = environment.get_library_venv_path("lib", str(library_file))

        assert venv.is_relative_to(root.resolve())

    def test_a_relative_value_resolves_against_the_workspace(
        self, environment: LibraryEnvironment, config: _Config
    ) -> None:
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = "envs"

        assert environment.environments_root() == (config.workspace_path / "envs").resolve()

    def test_a_home_relative_value_is_expanded(self, environment: LibraryEnvironment, config: _Config) -> None:
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = "~/gtn-envs"

        assert environment.environments_root() == (Path.home() / "gtn-envs").resolve()

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_unset_or_blank_means_no_root(
        self, environment: LibraryEnvironment, config: _Config, value: str | None
    ) -> None:
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = value

        assert environment.environments_root() is None

    def test_is_read_once_and_not_again_after_the_config_changes(
        self, environment: LibraryEnvironment, config: _Config, tmp_path: Path
    ) -> None:
        """A path that moved mid-session would strand `.venv-exec` and send a reset to an empty folder."""
        first_root = tmp_path / "first"
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(first_root)
        library_file = _library(tmp_path)

        with _writable(writable=True):
            before = environment.get_library_venv_path("lib", str(library_file))
            config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(tmp_path / "second")
            after = environment.get_library_venv_path("lib", str(library_file))
            config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = None
            unset_later = environment.get_library_venv_path("lib", str(library_file))

        assert before == after == unset_later
        assert before.is_relative_to(first_root.resolve())
        assert config.reads.count(LIBRARY_ENVIRONMENTS_DIRECTORY_KEY) == 1

    def test_unset_at_first_read_stays_unset(
        self, environment: LibraryEnvironment, config: _Config, tmp_path: Path
    ) -> None:
        library_file = _library(tmp_path)

        with _writable(writable=True):
            before = environment.get_library_venv_path("lib", str(library_file))
            config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(tmp_path / "envs")
            after = environment.get_library_venv_path("lib", str(library_file))

        assert before == after == library_file.parent / ".venv"


class TestBesideTheLibrary:
    def test_writable_folder_keeps_the_venv_beside_the_library(
        self, environment: LibraryEnvironment, tmp_path: Path
    ) -> None:
        library_file = _library(tmp_path)

        with _writable(writable=True):
            edit = environment.get_library_venv_path("lib", str(library_file))
            execution = environment.get_library_venv_path("lib", str(library_file), execution=True)

        assert edit == library_file.parent.absolute() / ".venv"
        assert execution == library_file.parent.absolute() / ".venv-exec"

    def test_existing_venv_in_a_read_only_folder_is_kept(self, environment: LibraryEnvironment, tmp_path: Path) -> None:
        """A venv built ahead of time, or by a developer's `uv sync`, stays where it is."""
        library_file = _library(tmp_path)
        _make_functional_venv(library_file.parent / ".venv")

        with _writable(writable=False):
            venv = environment.get_library_venv_path("lib", str(library_file))

        assert venv == library_file.parent.absolute() / ".venv"

    def test_broken_venv_in_a_read_only_folder_is_not_kept(
        self, environment: LibraryEnvironment, data_dir: Path, tmp_path: Path
    ) -> None:
        library_file = _library(tmp_path)
        (library_file.parent / ".venv").mkdir()

        with _writable(writable=False):
            venv = environment.get_library_venv_path("lib", str(library_file))

        assert venv.is_relative_to(data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME)


class TestReadOnlyFallback:
    def test_read_only_folder_falls_back_to_the_engine_data_directory(
        self, environment: LibraryEnvironment, data_dir: Path, tmp_path: Path
    ) -> None:
        library_file = _library(tmp_path)

        with _writable(writable=False):
            edit = environment.get_library_venv_path("lib", str(library_file))
            execution = environment.get_library_venv_path("lib", str(library_file), execution=True)

        fallback_root = data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME
        assert edit.parent.parent == fallback_root
        assert edit.parent.name.startswith("lib-")
        assert edit.name == ".venv"
        assert execution == edit.parent / ".venv-exec"

    def test_same_name_in_two_folders_gets_two_environments(
        self, environment: LibraryEnvironment, tmp_path: Path
    ) -> None:
        first = _library(tmp_path, "a/lib")
        second = _library(tmp_path, "b/lib")

        with _writable(writable=False):
            first_venv = environment.get_library_venv_path("Same Name", str(first))
            second_venv = environment.get_library_venv_path("Same Name", str(second))

        assert first_venv != second_venv
        assert first_venv.parent.parent == second_venv.parent.parent

    def test_key_is_stable_across_spellings_of_the_same_folder(
        self, environment: LibraryEnvironment, tmp_path: Path
    ) -> None:
        library_file = _library(tmp_path)
        other_spelling = tmp_path / "lib" / ".." / "lib" / library_file.name

        with _writable(writable=False):
            venv = environment.get_library_venv_path("lib", str(library_file))
            same_venv = environment.get_library_venv_path("lib", str(other_spelling))

        assert venv == same_venv

    @pytest.mark.parametrize("name", ["../evil lib", "a/b\\c", "..", "näme:*?"])
    def test_a_hostile_name_stays_one_folder_under_the_root(
        self, environment: LibraryEnvironment, data_dir: Path, tmp_path: Path, name: str
    ) -> None:
        library_file = _library(tmp_path)

        with _writable(writable=False):
            venv = environment.get_library_venv_path(name, str(library_file))

        fallback_root = data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME
        assert venv.parent.parent == fallback_root
        assert venv.parent.name not in {"", ".", ".."}
        assert set(venv.parent.name) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")

    def test_sanitized_name_is_kept_recognizable(self, environment: LibraryEnvironment, tmp_path: Path) -> None:
        library_file = _library(tmp_path)

        with _writable(writable=False):
            venv = environment.get_library_venv_path("../evil lib", str(library_file))

        assert venv.parent.name.startswith(".._evil_lib-")


class TestFallbackLog:
    @pytest.fixture
    def quiet_build(self) -> Generator[AsyncMock, None, None]:
        """Stand in for `uv venv` so nothing is built, and let the disk check pass."""
        with (
            patch(f"{ENVIRONMENT_MODULE}.find_uv_bin", return_value="uv"),
            patch(f"{ENVIRONMENT_MODULE}.subprocess_run", new_callable=AsyncMock) as run,
            patch(f"{ENVIRONMENT_MODULE}.OSManager.check_available_disk_space", return_value=True),
        ):
            yield run

    @pytest.mark.asyncio
    async def test_creating_a_fallback_venv_says_where_it_went(
        self,
        environment: LibraryEnvironment,
        tmp_path: Path,
        quiet_build: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        library_file = _library(tmp_path)
        with _writable(writable=False):
            venv = environment.get_library_venv_path("lib", str(library_file))

        with caplog.at_level(logging.INFO, logger="griptape_nodes"):
            result = await environment.init_library_venv(venv)

        assert not result.reused
        quiet_build.assert_awaited_once()
        messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
        assert any(str(venv) in message and "read-only" in message for message in messages)

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("quiet_build")
    async def test_reusing_a_fallback_venv_logs_nothing_about_it(
        self,
        environment: LibraryEnvironment,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        library_file = _library(tmp_path)
        with _writable(writable=False):
            venv = environment.get_library_venv_path("lib", str(library_file))
        _make_functional_venv(venv)

        with caplog.at_level(logging.INFO, logger="griptape_nodes"):
            result = await environment.init_library_venv(venv)

        assert result.reused
        assert not any("read-only" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("quiet_build")
    async def test_creating_a_venv_beside_the_library_logs_nothing_about_it(
        self,
        environment: LibraryEnvironment,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        library_file = _library(tmp_path)
        with _writable(writable=True):
            venv = environment.get_library_venv_path("lib", str(library_file))

        with caplog.at_level(logging.INFO, logger="griptape_nodes"):
            await environment.init_library_venv(venv)

        assert not any("read-only" in record.getMessage() for record in caplog.records)


def _worker_manager(environments_root: Path | None, pre_project_environ: dict[str, str]) -> WorkerManager:
    engine = MagicMock()
    engine.project_manager.get_pre_project_environ.return_value = pre_project_environ
    engine.library_manager.environment.execution_site_packages.return_value = None
    engine.library_manager.environment.environments_root.return_value = environments_root
    manager = WorkerManager(engine=engine, event_manager=MagicMock())
    manager._orchestrator_static_server_base_url = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return manager


class TestWorkerEnvironment:
    @pytest.mark.asyncio
    async def test_worker_gets_the_orchestrators_snapshot(self, tmp_path: Path) -> None:
        root = tmp_path / "envs"
        manager = _worker_manager(root, {ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR: "/stale/from/launch"})

        worker_environ = await manager._base_worker_environ("lib", "lib")

        assert worker_environ[ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR] == str(root)

    @pytest.mark.asyncio
    async def test_worker_gets_an_empty_value_when_the_snapshot_is_unset(self) -> None:
        """Present but empty, so the worker does not read a folder added to the config file later."""
        manager = _worker_manager(None, {ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR: "/stale/from/launch"})

        worker_environ = await manager._base_worker_environ("lib", "lib")

        assert worker_environ[ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR] == ""

    @pytest.mark.asyncio
    async def test_general_purpose_worker_gets_the_snapshot_too(self, tmp_path: Path) -> None:
        root = tmp_path / "envs"
        manager = _worker_manager(root, {})

        worker_environ = await manager._base_worker_environ(None, None)

        assert worker_environ[ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR] == str(root)


class TestWorkerReadsTheOrchestratorsValue:
    def test_orchestrator_value_wins_over_the_config(
        self, environment: LibraryEnvironment, config: _Config, tmp_path: Path
    ) -> None:
        from_orchestrator = (tmp_path / "from-orchestrator").resolve()
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(tmp_path / "from-config")

        with patch.dict(os.environ, {ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR: str(from_orchestrator)}):
            assert environment.environments_root() == from_orchestrator
        assert LIBRARY_ENVIRONMENTS_DIRECTORY_KEY not in config.reads

    @pytest.mark.parametrize("value", ["", "   "])
    def test_empty_orchestrator_value_wins_over_the_config(
        self, environment: LibraryEnvironment, config: _Config, tmp_path: Path, value: str
    ) -> None:
        config.values[LIBRARY_ENVIRONMENTS_DIRECTORY_KEY] = str(tmp_path / "from-config")

        with patch.dict(os.environ, {ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR: value}):
            assert environment.environments_root() is None
        assert LIBRARY_ENVIRONMENTS_DIRECTORY_KEY not in config.reads


@pytest.mark.skipif(
    platform.system() == "Windows", reason="xdg_base_dirs cannot find XDG_CONFIG_HOME on Windows on GitHub Actions"
)
class TestWorkerAndConfigFile:
    def test_empty_orchestrator_value_hides_a_folder_added_to_the_config_file(
        self, isolate_user_config: Path, tmp_path: Path
    ) -> None:
        """The orchestrator started with the setting unset; a folder added to the file since must not reach a worker."""
        isolate_user_config.write_text(
            json.dumps({"library": {"environments_directory": str(tmp_path / "added-later")}}), encoding="utf-8"
        )

        with patch.dict(os.environ, {ORCHESTRATOR_ENVIRONMENTS_DIRECTORY_ENV_VAR: ""}):
            config_manager = ConfigManager()
            config_manager.load_configs()
            engine = MagicMock()
            engine.config_manager = config_manager

            assert LibraryEnvironment(engine).environments_root() is None

    def test_config_file_applies_without_the_orchestrator_value(
        self, isolate_user_config: Path, tmp_path: Path
    ) -> None:
        from_file = tmp_path / "from-file"
        isolate_user_config.write_text(
            json.dumps({"library": {"environments_directory": str(from_file)}}), encoding="utf-8"
        )

        config_manager = ConfigManager()
        config_manager.load_configs()
        engine = MagicMock()
        engine.config_manager = config_manager

        assert LibraryEnvironment(engine).environments_root() == from_file.resolve()
