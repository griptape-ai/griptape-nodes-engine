"""Request orchestration for built-in image preview encoders."""

from __future__ import annotations

from abc import abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.retained_mode.events.os_events import (
    ReadFileRequest,
    ReadFileResultSuccess,
    WriteFileRequest,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.events.project_events import GetPathForMacroRequest, GetPathForMacroResultSuccess
from griptape_nodes.retained_mode.file_metadata.workflow_metadata import writing_image_preview
from griptape_nodes.retained_mode.managers.artifact_providers.base_artifact_preview_generator import (
    BaseArtifactPreviewGenerator,
)
from griptape_nodes.utils.async_utils import to_thread

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@contextmanager
def image_preview_write() -> Iterator[None]:
    """Keep preview publication on its existing metadata merge policy."""
    token = writing_image_preview.set(True)
    try:
        yield
    finally:
        writing_image_preview.reset(token)


class BaseImagePreviewGenerator(BaseArtifactPreviewGenerator):
    """Read original bytes and publish an encoded preview through engine requests."""

    async def attempt_generate_preview(self) -> str:
        """Read and publish bytes through engine requests, rendering off the event loop."""
        read = await self.engine.ahandle_request(
            ReadFileRequest(
                file_path=self.source_file_location,
                workspace_only=False,
                return_raw_bytes=True,
            )
        )
        if not isinstance(read, ReadFileResultSuccess):
            raise OSError(str(read.result_details))
        if not isinstance(read.content, bytes):
            msg = f"Attempted to load image '{self.source_file_location}'. Failed due to the source containing text instead of image bytes."
            raise OSError(msg)
        temp_result = await self.engine.ahandle_request(
            GetPathForMacroRequest(parsed_macro=ParsedMacro("{temp}"), variables={})
        )
        if not isinstance(temp_result, GetPathForMacroResultSuccess):
            msg = f"Attempted to prepare temporary encoding for '{self.source_file_location}'. Failed due to {temp_result.result_details}."
            raise OSError(msg)
        max_source_pixels = self.engine.config_manager.get_config_value("max_thumbnail_source_pixels", cast_type=int)
        encode_preview = self._build_preview_encoder(max_source_pixels=max_source_pixels)
        content = await to_thread(encode_preview, read.content, temp_result.absolute_path)
        destination = str(Path(self.destination_preview_directory) / self.destination_preview_file_name)
        with image_preview_write():
            result = await self.engine.ahandle_request(WriteFileRequest(file_path=destination, content=content))
        if not isinstance(result, WriteFileResultSuccess):
            msg = f"Attempted to write preview '{destination}' for '{self.source_file_location}'. Failed due to {result.result_details}."
            raise OSError(msg)
        return Path(result.final_file_path).name

    @abstractmethod
    def _build_preview_encoder(self, *, max_source_pixels: int) -> Callable[[bytes, Path], bytes]:
        """Read encoder settings and return the worker operation."""
