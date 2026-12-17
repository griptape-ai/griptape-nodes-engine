"""Test that the built-in image provider selects both preview generators."""

import builtins
import logging
import os
import runpy
import subprocess
import sys
from importlib.util import find_spec
from inspect import getfile
from pathlib import Path
from typing import Any

import pytest

from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image import image_artifact_provider_selection
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider
from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.pil_thumbnail_generator import (
    PILThumbnailGenerator,
)


@pytest.mark.parametrize(
    ("setting", "openimageio_absent", "backend"),
    [
        (None, False, "Pillow"),
        ("pillow", False, "Pillow"),
        ("openimageio", False, "OpenImageIO"),
        ("openimageio", True, "Pillow"),
    ],
)
def test_startup_registers_image_provider_and_generates_preview(
    tmp_path: Path, setting: str | None, *, openimageio_absent: bool, backend: str
) -> None:
    """Exercise provider registration and preview publication in a fresh interpreter."""
    if not openimageio_absent and find_spec("OpenImageIO") is None:
        pytest.skip("This case requires OpenImageIO alongside Pillow")
    script = """
import asyncio
import importlib.abc
import logging
import sys
from io import StringIO
from pathlib import Path
from PIL import Image

class BlockOpenImageIO(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "OpenImageIO" or fullname.startswith("OpenImageIO."):
            raise ModuleNotFoundError("OpenImageIO intentionally absent", name="OpenImageIO")
        return None

if sys.argv[3] == "absent":
    sys.meta_path.insert(0, BlockOpenImageIO())

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete
from griptape_nodes.retained_mode.events.artifact_events import (
    GeneratePreviewRequest, GeneratePreviewResultSuccess, ListArtifactProvidersRequest, ListArtifactProvidersResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath

async def main():
    engine = Engine()
    messages = StringIO()
    logger = logging.getLogger("griptape_nodes")
    logger.setLevel(logging.INFO)
    logger.addHandler(logging.StreamHandler(messages))

    def backend_messages():
        return [
            line for line in messages.getvalue().splitlines()
            if line.startswith(("Standard thumbnail backend:", "Loaded Image artifact provider:"))
        ]

    await engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete())
    expected_messages = [f"Standard thumbnail backend: {sys.argv[2]}"]
    assert backend_messages() == expected_messages, messages.getvalue()
    result = await engine.ahandle_request(ListArtifactProvidersRequest())
    assert isinstance(result, ListArtifactProvidersResultSuccess), result
    assert result.friendly_names.count("Image") == 1

    provider = engine.artifact_manager.provider_for_write("source.png")
    assert provider is not None
    if sys.argv[2] == "Pillow":
        from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import ImageArtifactProvider
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.pil_thumbnail_generator import PILThumbnailGenerator
        assert type(provider) is ImageArtifactProvider
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.pil_rounded_preview_generator import PILRoundedPreviewGenerator
        assert provider.get_default_preview_generators() == [PILThumbnailGenerator, PILRoundedPreviewGenerator]
    else:
        from griptape_nodes.retained_mode.managers.artifact_providers.image.openimageio_artifact_provider import OpenImageIOArtifactProvider
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_thumbnail_generator import OpenImageIOThumbnailGenerator
        assert type(provider) is OpenImageIOArtifactProvider
        from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.openimageio_rounded_preview_generator import OpenImageIORoundedPreviewGenerator
        assert provider.get_default_preview_generators() == [OpenImageIOThumbnailGenerator, OpenImageIORoundedPreviewGenerator]

    root = Path(sys.argv[1])
    source = root / "source.png"
    with Image.new("RGB", (8, 4), "red") as image:
        image.save(source)
    generator_name = provider.get_default_preview_generator()
    filename = await provider.attempt_generate_preview(generator_name, str(source), "png", str(root), "preview.png", {})
    content = (root / filename).read_bytes()
    assert content.startswith(b"\\x89PNG")

    rounded_source = root / "rounded-source.png"
    with Image.new("RGBA", (64, 64), (255, 0, 0, 128)) as image:
        image.save(rounded_source)
    rounded = await engine.ahandle_request(GeneratePreviewRequest(
        macro_path=MacroPath(ParsedMacro(str(rounded_source)), {}),
        artifact_provider_name="Image",
        preview_generator_name="Rounded Image Preview Generation",
        preview_generator_parameters={"corner_radius_percent": 10},
        format="png",
    ))
    assert isinstance(rounded, GeneratePreviewResultSuccess), rounded
    assert isinstance(rounded.paths_to_preview, str)
    with Image.open(rounded.paths_to_preview) as preview:
        corner = preview.getpixel((0, 0))
        middle = preview.getpixel((32, 32))
    assert corner[3] == 0
    assert middle[3] == (255 if sys.argv[2] == "Pillow" else 128)

    corrupt = root / "corrupt.png"
    corrupt.write_bytes(b"\\x89PNG\\r\\n\\x1a\\ncorrupt")
    try:
        await provider.attempt_generate_preview(generator_name, str(corrupt), "png", str(root), "bad.png", {})
    except (OSError, ValueError):
        pass
    else:
        raise AssertionError("Corrupt source unexpectedly succeeded")
    assert backend_messages() == expected_messages, messages.getvalue()

asyncio.run(main())
"""
    env = os.environ.copy()
    env["GTN_CONFIG_WORKSPACE_DIRECTORY"] = str(tmp_path)
    env["PYTHONPATH"] = str(Path(__file__).parents[6] / "src")
    env.pop("GTN_CONFIG_IMAGE_PROCESSING_BACKEND", None)
    if setting is not None:
        env["GTN_CONFIG_IMAGE_PROCESSING_BACKEND"] = setting
    availability = "absent" if openimageio_absent else "installed"
    result = subprocess.run(  # noqa: S603 - Fixed local interpreter and test script.
        [sys.executable, "-c", script, str(tmp_path), backend, availability],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_broken_openimageio_import_is_not_hidden_by_fallback(tmp_path: Path) -> None:
    """An installed backend failure surfaces when the engine imports it."""
    package = tmp_path / "OpenImageIO.py"
    package.write_text("raise ImportError('native library failed to load')\n", encoding="utf-8")
    env = os.environ.copy()
    env["GTN_CONFIG_WORKSPACE_DIRECTORY"] = str(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(Path(__file__).parents[6] / "src")])
    script = """
import asyncio
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.app_events import AppInitializationComplete

engine = Engine()
asyncio.run(engine.artifact_manager.on_app_initialization_complete(AppInitializationComplete()))
"""
    result = subprocess.run(  # noqa: S603 - Fixed local interpreter and test script.
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode != 0
    assert "native library failed to load" in result.stderr


def test_explicit_pillow_registration_uses_pillow_with_openimageio_installed(engine: Engine) -> None:
    """Explicit Pillow registration keeps its standard generator when OpenImageIO is available."""
    if find_spec("OpenImageIO") is None:
        pytest.skip("This case requires OpenImageIO alongside Pillow")

    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess)
    provider = engine.artifact_manager.provider_for_write("test.png")
    assert type(provider) is ImageArtifactProvider
    standard = [
        generator
        for generator in provider.get_default_preview_generators()
        if generator.get_friendly_name() == provider.get_default_preview_generator()
    ]
    assert standard == [PILThumbnailGenerator]


def test_selection_falls_back_when_openimageio_is_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Select the Pillow provider, with a warning, when OpenImageIO is chosen but absent."""
    namespace = _run_selection_with_missing_dependency(monkeypatch, "OpenImageIO")
    with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
        selected_provider = namespace["get_image_artifact_provider_class"]("openimageio")

    assert selected_provider is ImageArtifactProvider
    assert "OpenImageIO not being installed" in caplog.text


@pytest.mark.parametrize("backend", ["pillow", "unknown"])
def test_selection_uses_pillow_unless_openimageio_is_chosen(backend: str) -> None:
    """Select the Pillow provider for any backend other than OpenImageIO."""
    selected_provider = image_artifact_provider_selection.get_image_artifact_provider_class(backend)

    assert selected_provider is ImageArtifactProvider


@pytest.mark.parametrize("backend", ["openimageio", "OpenImageIO"])
def test_selection_uses_openimageio_when_chosen_and_installed(backend: str) -> None:
    """Select the OpenImageIO provider when it is chosen, in any case, and installed."""
    if find_spec("OpenImageIO") is None:
        pytest.skip("This case requires OpenImageIO")

    selected_provider = image_artifact_provider_selection.get_image_artifact_provider_class(backend)

    assert selected_provider.standard_thumbnail_backend == "OpenImageIO"


def test_selection_propagates_other_missing_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report missing dependencies of an installed OpenImageIO backend."""
    with pytest.raises(ModuleNotFoundError) as failure:
        _run_selection_with_missing_dependency(monkeypatch, "native_dependency")

    assert failure.value.name == "native_dependency"


def _run_selection_with_missing_dependency(monkeypatch: pytest.MonkeyPatch, missing: str) -> dict[str, Any]:
    original_import = builtins.__import__
    provider_module = f"{image_artifact_provider_selection.__package__}.openimageio_artifact_provider"

    def import_provider(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == provider_module:
            msg = f"No module named {missing!r}"
            raise ModuleNotFoundError(msg, name=missing)
        return original_import(name, *args, **kwargs)

    with monkeypatch.context() as scoped_patch:
        scoped_patch.setattr(builtins, "__import__", import_provider)
        return runpy.run_path(getfile(image_artifact_provider_selection))
