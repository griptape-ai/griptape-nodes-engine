"""Registering a library from a folder this user cannot write to, end to end.

The folder is made read-only with `chmod`, nothing about writability is patched, and the library goes
through the real `RegisterLibraryFromFileRequest` with real `uv venv` builds. The branches of
`get_library_venv_path` are covered with writability patched in `test_library_environment_venv_path.py`;
this checks that they hold together against a real filesystem.

POSIX and non-root only: root ignores the permission bits, and Windows ignores them for folders.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.events.library_events import (
    RegisterLibraryFromFileRequest,
    RegisterLibraryFromFileResultSuccess,
    ResetLibraryRequest,
    ResetLibraryResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.managers.library.environment import FALLBACK_ENVIRONMENTS_DIR_NAME
from griptape_nodes.retained_mode.managers.settings import LIBRARY_ENVIRONMENTS_DIRECTORY_KEY
from griptape_nodes.utils.engine_dirs import DATA_DIR_ENV_VAR
from griptape_nodes.utils.uv_utils import is_venv_functional

if TYPE_CHECKING:
    from collections.abc import Generator

    from griptape_nodes.retained_mode.engine import Engine

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs POSIX permissions that bind this user"
)

_FIXTURE_LIBRARY_DIR = Path(__file__).parent / "fixtures" / "read_only_library"
_LIBRARY_FILE_NAME = "griptape_nodes_library.json"
_READ_ONLY = stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
_WRITABLE = _READ_ONLY | stat.S_IWUSR

# A package built here as a wheel, so the execution environment installs without reaching PyPI.
_EXEC_PACKAGE = "gtn_read_only_fixture_dep"
_EXEC_PACKAGE_VERSION = "0.1.0"

# Modules registering the fixture library adds to `sys.modules`.
_LIBRARY_MODULE_PREFIXES = ("griptape_nodes.node_libraries.", "gtn_dynamic_module_")


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the engine data directory at a temporary folder, so no venv lands in the real one."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(data))
    return data


@pytest.fixture
def clean_engine(engine: Engine, data_dir: Path) -> Generator[Engine, None, None]:  # noqa: ARG001 (isolates the data dir first)
    """An engine with no libraries, whose registrations leave nothing behind in this process.

    The engine itself is rebuilt for every test, and with it `LibraryEnvironment`'s snapshot of
    `library.environments_directory`. What outlives it is process-wide: the library registry, the
    library's modules, and the paths registration puts on `sys.path`.
    """
    saved_sys_path = list(sys.path)
    saved_modules = set(sys.modules)
    LibraryRegistry._clear()
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    yield engine
    LibraryRegistry._clear()
    for module_name in set(sys.modules) - saved_modules:
        if module_name.startswith(_LIBRARY_MODULE_PREFIXES):
            del sys.modules[module_name]
    sys.path[:] = saved_sys_path


@pytest.fixture
def read_only_folders() -> Generator[list[Path], None, None]:
    """Folders a test made read-only, made writable again afterwards so pytest can delete them."""
    folders: list[Path] = []
    yield folders
    for folder in folders:
        folder.chmod(_WRITABLE)


def _read_only_library(
    tmp_path: Path,
    read_only_folders: list[Path],
    library_name: str,
    *,
    execution_dependencies: list[str] | None = None,
) -> Path:
    """Copy the fixture library under `library_name`, make its folder read-only, and return its manifest."""
    library_dir = tmp_path / "library"
    shutil.copytree(_FIXTURE_LIBRARY_DIR, library_dir)
    library_file = library_dir / _LIBRARY_FILE_NAME
    manifest = json.loads(library_file.read_text(encoding="utf-8"))
    manifest["name"] = library_name
    if execution_dependencies is not None:
        dependencies = manifest["metadata"]["dependencies"]
        dependencies["pip_dependencies_exec"] = execution_dependencies
        # Fails the install outright, rather than flakily, if anything ever needs the network.
        dependencies["pip_install_flags"] = ["--offline"]
    library_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    library_dir.chmod(_READ_ONLY)
    read_only_folders.append(library_dir)
    assert not os.access(library_dir, os.W_OK)
    return library_file


def _build_wheel(wheel_dir: Path) -> Path:
    """Write a dependency-free wheel of `_EXEC_PACKAGE`, so installing it needs no index."""
    wheel_dir.mkdir()
    dist_info = f"{_EXEC_PACKAGE}-{_EXEC_PACKAGE_VERSION}.dist-info"
    files = {
        f"{_EXEC_PACKAGE}/__init__.py": "",
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {_EXEC_PACKAGE}\nVersion: {_EXEC_PACKAGE_VERSION}\n",
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record_lines = []
    for name, content in files.items():
        data = content.encode("utf-8")
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{name},sha256={digest},{len(data)}")
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = "\n".join(record_lines) + "\n"

    wheel_path = wheel_dir / f"{_EXEC_PACKAGE}-{_EXEC_PACKAGE_VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as wheel:
        for name, content in files.items():
            wheel.writestr(name, content)
    return wheel_path


def _contents(folder: Path) -> set[Path]:
    return {path.relative_to(folder) for path in folder.rglob("*")}


def _only_entry(folder: Path) -> Path:
    """The one environment folder `folder` holds, named `<library>-<folder hash>`."""
    entries = list(folder.iterdir())
    assert len(entries) == 1, entries
    return entries[0]


async def _register(engine: Engine, library_file: Path) -> RegisterLibraryFromFileResultSuccess:
    result = await engine.ahandle_request(RegisterLibraryFromFileRequest(file_path=str(library_file)))
    assert isinstance(result, RegisterLibraryFromFileResultSuccess), result.result_details
    return result


@pytest.mark.asyncio
async def test_read_only_library_builds_its_environment_in_the_data_dir(
    clean_engine: Engine, data_dir: Path, tmp_path: Path, read_only_folders: list[Path]
) -> None:
    """A library in a read-only folder loads, with its `.venv` under `library_environments/<key>/`."""
    library_file = _read_only_library(tmp_path, read_only_folders, "Read Only Data Dir Library")
    library_dir = library_file.parent
    contents_before = _contents(library_dir)

    result = await _register(clean_engine, library_file)

    environment_dir = _only_entry(data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME)
    assert environment_dir.name.startswith("Read_Only_Data_Dir_Library-")
    assert is_venv_functional(environment_dir / ".venv")
    assert not (environment_dir / ".venv-exec").exists()
    environment = clean_engine.library_manager.environment
    assert environment.get_library_venv_path(result.library_name, str(library_file)) == environment_dir / ".venv"
    assert _contents(library_dir) == contents_before


@pytest.mark.asyncio
async def test_environments_directory_setting_holds_the_environment(
    clean_engine: Engine, data_dir: Path, tmp_path: Path, read_only_folders: list[Path]
) -> None:
    """With `library.environments_directory` set, the `.venv` goes there instead of the data dir."""
    environments_root = tmp_path / "environments"
    clean_engine.config_manager.set_config_value(LIBRARY_ENVIRONMENTS_DIRECTORY_KEY, str(environments_root))
    # The setting is read once per engine; nothing may have read it before the value above was set.
    assert clean_engine.library_manager.environment.environments_root() == environments_root
    library_file = _read_only_library(tmp_path, read_only_folders, "Read Only Setting Library")
    contents_before = _contents(library_file.parent)

    await _register(clean_engine, library_file)

    environment_dir = _only_entry(environments_root)
    assert environment_dir.name.startswith("Read_Only_Setting_Library-")
    assert is_venv_functional(environment_dir / ".venv")
    assert not (data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME).exists()
    assert _contents(library_file.parent) == contents_before


@pytest.mark.asyncio
async def test_execution_environment_is_relocated_and_reset_removes_both(
    clean_engine: Engine, data_dir: Path, tmp_path: Path, read_only_folders: list[Path]
) -> None:
    """`.venv-exec` lands beside the relocated `.venv`, and resetting the library removes both.

    Registration put the relocated `.venv` on this process's import path, so the reset waits for the
    next engine start; `apply_pending_resets` is what that start runs.
    """
    wheel_path = _build_wheel(tmp_path / "wheels")
    library_file = _read_only_library(
        tmp_path, read_only_folders, "Read Only Exec Library", execution_dependencies=[str(wheel_path)]
    )
    contents_before = _contents(library_file.parent)
    environment = clean_engine.library_manager.environment

    result = await _register(clean_engine, library_file)

    environment_dir = _only_entry(data_dir / FALLBACK_ENVIRONMENTS_DIR_NAME)
    edit_venv = environment_dir / ".venv"
    exec_venv = environment_dir / ".venv-exec"
    assert is_venv_functional(edit_venv)
    assert is_venv_functional(exec_venv)
    execution_site_packages = environment.execution_site_packages(result.library_name)
    assert execution_site_packages is not None
    assert Path(execution_site_packages).is_relative_to(exec_venv)
    assert (Path(execution_site_packages) / _EXEC_PACKAGE / "__init__.py").is_file()
    assert _contents(library_file.parent) == contents_before

    reset_result = await clean_engine.ahandle_request(ResetLibraryRequest(library_name=result.library_name))

    assert isinstance(reset_result, ResetLibraryResultSuccess), reset_result.result_details
    assert reset_result.restart_required
    assert reset_result.removed_paths == []
    reset = clean_engine.library_manager.reset
    pending = json.loads(reset.pending_resets_path().read_text(encoding="utf-8"))
    assert pending["env_paths"] == [str(edit_venv), str(exec_venv)]

    await reset.apply_pending_resets()

    assert not edit_venv.exists()
    assert not exec_venv.exists()
    assert not reset.pending_resets_path().exists()
    assert _contents(library_file.parent) == contents_before
