"""The provenance query requests, answered from a copy of a real provenance store.

`fixtures/provenance_workspace` is a workspace whose `griptape-nodes-provenance` folder holds
records an application wrote: four by-path records (two images, a video and a full-snapshot audio
file) with their by-hash pointers, and the two images' bytes under `outputs/images`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from griptape_nodes.common.macro_parser import ParsedMacro
from griptape_nodes.common.project_templates.situation import BuiltInSituation
from griptape_nodes.retained_mode.events.artifact_events import RegisterArtifactProviderRequest
from griptape_nodes.retained_mode.events.artifact_provenance_events import (
    GetProvenanceForArtifactRequest,
    GetProvenanceForArtifactResultFailure,
    GetProvenanceForArtifactResultSuccess,
    GetProvenancePayloadRequest,
    GetProvenancePayloadResultFailure,
    GetProvenancePayloadResultSuccess,
    ListProvenancedArtifactsRequest,
    ListProvenancedArtifactsResultFailure,
    ListProvenancedArtifactsResultSuccess,
    ListProvenanceRecordsForArtifactRequest,
    ListProvenanceRecordsForArtifactResultFailure,
    ListProvenanceRecordsForArtifactResultSuccess,
    ListProvenanceRecordsForHashRequest,
    ListProvenanceRecordsForHashResultFailure,
    ListProvenanceRecordsForHashResultSuccess,
    ProvenanceMatchOrigin,
    ProvenanceQueryFailureReason,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.project_events import (
    AttemptMapAbsolutePathToProjectRequest,
    AttemptMapAbsolutePathToProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultSuccess,
    GetSituationRequest,
    GetSituationResultSuccess,
    MacroPath,
)
from griptape_nodes.retained_mode.file_metadata import provenance_record
from griptape_nodes.retained_mode.file_metadata.provenance_record import (
    OTHER_MACHINES_DIR_NAME,
    SERIALIZED_NODE_FORMAT,
    ByHashPointer,
    dump_pointer_yaml,
    dump_record_yaml,
    load_record_yaml,
)
from griptape_nodes.retained_mode.managers import provenance_query_manager
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointDenial,
    CheckpointFailure,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.request_handlers import RequestScope

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.managers.provenance_query_manager import ProvenanceQueryManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

_FIXTURE_WORKSPACE = Path(__file__).parent / "fixtures" / "provenance_workspace"
_STORE_DIR = "griptape-nodes-provenance"
_MADE_IMAGE = "outputs/images/made_image_v001.png"
_EDITED_IMAGE = "outputs/images/edited_image_v001.png"
_MADE_IMAGE_RECORD_ID = "20261204T213618168134Z-dd0a9a9e"
_MADE_IMAGE_HASH = "blake2b-256:6047963322315c41541387bea2b2ccb8037569d6f6527c48ffb35b2785b24d93"
_MADE_IMAGE_RECORD = f"by-path/{_MADE_IMAGE}/{_MADE_IMAGE_RECORD_ID}.yaml"
_MADE_IMAGE_POINTER_DIR = "by-hash/60/6047963322315c41541387bea2b2ccb8037569d6f6527c48ffb35b2785b24d93"
_DENIAL_DETAIL = "This project does not allow reading provenance."
# Where the application saved the made image, as its record says, in the spelling the checkpoint is
# asked about: normalized for this computer, which on Windows turns its slashes around.
_MADE_IMAGE_SAVED_PATH = os.path.normpath("/home/artist/workspace/outputs/images/made_image_v001.png")


@pytest.fixture
def workspace(tmp_path: Path, engine: Engine) -> Path:
    """A writable copy of the fixture workspace, set as the engine's workspace."""
    workspace = tmp_path.resolve() / "workspace"
    shutil.copytree(_FIXTURE_WORKSPACE, workspace)
    engine.config_manager.workspace_path = workspace
    return workspace


@pytest.fixture
def store(workspace: Path) -> Path:
    """The provenance store inside the test workspace."""
    return workspace / _STORE_DIR


@pytest.fixture
def manager(workspace: Path, engine: Engine) -> ProvenanceQueryManager:  # noqa: ARG001
    """The engine's provenance query manager, pointed at the test workspace."""
    return engine.provenance_query_manager


@pytest.fixture
def checkpoints(engine: Engine) -> Iterator[list[AuthorizationCheckpoint]]:
    """Install a hook that denies every checkpoint, recording each one it is asked."""
    asked: list[AuthorizationCheckpoint] = []

    def deny(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial:
        asked.append(checkpoint)
        return CheckpointDenial(failures=(CheckpointFailure(detail=_DENIAL_DETAIL),))

    engine.event_manager.add_authorization_hook(deny)
    yield asked
    engine.event_manager.remove_authorization_hook(deny)


@pytest.fixture
def denied_subjects(engine: Engine) -> Iterator[set[tuple[CheckpointSubjectType, str]]]:
    """Install a hook that denies only the (subject type, subject id) pairs added to the returned set."""
    denied: set[tuple[CheckpointSubjectType, str]] = set()

    def deny_listed(checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
        if (checkpoint.subject_type, checkpoint.subject_id) not in denied:
            return None
        return CheckpointDenial(failures=(CheckpointFailure(detail=_DENIAL_DETAIL),))

    engine.event_manager.add_authorization_hook(deny_listed)
    yield denied
    engine.event_manager.remove_authorization_hook(deny_listed)


def _add_record(store: Path, artifact: str, record_id: str, *, schema_version: str = "1.0.0") -> Path:
    """Write a copy of the made image's record for `artifact` under a new id, with its pointer, as the writer would."""
    record = load_record_yaml((store / _MADE_IMAGE_RECORD).read_text(encoding="utf-8"))
    record = record.model_copy(update={"record_id": record_id, "schema_version": schema_version})
    record_file = store / "by-path" / artifact / f"{record_id}.yaml"
    record_file.parent.mkdir(parents=True, exist_ok=True)
    record_file.write_text(dump_record_yaml(record), encoding="utf-8")
    _point_at(store, record_file, os.path.normpath(store.parent / artifact))
    return record_file


def _point_at(store: Path, record_file: Path, artifact_path: str) -> None:
    """Write the made image's bytes' pointer to `record_file`: relative inside the store, absolute outside it."""
    record = record_file.as_posix()
    if record_file.is_relative_to(store):
        record = record_file.relative_to(store).as_posix()
    pointer = ByHashPointer(record=record, artifact_path=artifact_path)
    (store / _MADE_IMAGE_POINTER_DIR / record_file.name).write_text(dump_pointer_yaml(pointer), encoding="utf-8")


class TestGetProvenanceForArtifact:
    @pytest.mark.parametrize(
        "macro_path",
        [
            _MADE_IMAGE,
            "{outputs}/images/made_image_v001.png",
            MacroPath(parsed_macro=ParsedMacro("{outputs}/images/made_image_v001.png"), variables={}),
            "outputs/images/../images/made_image_v001.png",
        ],
        ids=["workspace-relative", "macro-string", "macro-path", "dot-dot"],
    )
    @pytest.mark.asyncio
    async def test_finds_the_record_by_any_spelling(
        self, manager: ProvenanceQueryManager, store: Path, macro_path: str | MacroPath
    ) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=macro_path)
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.record.record_id == _MADE_IMAGE_RECORD_ID
        assert result.record_path == str(store / _MADE_IMAGE_RECORD)
        assert result.matched_by == ProvenanceMatchOrigin.PATH
        assert result.is_stale is False
        assert result.record.payload.has_serialized_node is True

    @pytest.mark.asyncio
    async def test_absolute_path_finds_the_record(self, manager: ProvenanceQueryManager, workspace: Path) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=str(workspace / _EDITED_IMAGE))
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.record.sources[0].record_id == _MADE_IMAGE_RECORD_ID

    @pytest.mark.asyncio
    async def test_returns_the_latest_or_the_named_record(self, manager: ProvenanceQueryManager, store: Path) -> None:
        newer = _add_record(store, _MADE_IMAGE, "20261205T000000000000Z-00000000")

        latest = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
        )
        named = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE, record_id=_MADE_IMAGE_RECORD_ID)
        )

        assert isinstance(latest, GetProvenanceForArtifactResultSuccess)
        assert latest.record_path == str(newer)
        assert isinstance(named, GetProvenanceForArtifactResultSuccess)
        assert named.record.record_id == _MADE_IMAGE_RECORD_ID

    @pytest.mark.asyncio
    async def test_changed_file_is_stale(self, manager: ProvenanceQueryManager, workspace: Path) -> None:
        (workspace / _MADE_IMAGE).write_bytes(b"different bytes")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.is_stale is True

    @pytest.mark.asyncio
    async def test_missing_file_has_unknown_staleness(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="outputs/videos/made_video_v001.mp4")
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.is_stale is None

    @pytest.mark.asyncio
    async def test_renamed_file_is_found_by_its_content_hash(
        self, manager: ProvenanceQueryManager, workspace: Path, store: Path
    ) -> None:
        shutil.copy(workspace / _MADE_IMAGE, workspace / "renamed.png")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="renamed.png")
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.matched_by == ProvenanceMatchOrigin.HASH
        assert result.record.record_id == _MADE_IMAGE_RECORD_ID
        assert result.record_path == str(store / _MADE_IMAGE_RECORD)
        assert result.is_stale is False

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes need a POSIX filesystem")
    @pytest.mark.asyncio
    async def test_a_pipe_is_not_hashed(self, manager: ProvenanceQueryManager, workspace: Path) -> None:
        # Reading a pipe with no writer blocks forever, so this only returns if the lookup skips it.
        os.mkfifo(workspace / "pipe.png")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="pipe.png")
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS

    @pytest.mark.asyncio
    async def test_file_without_records(self, manager: ProvenanceQueryManager, workspace: Path) -> None:
        (workspace / "unrecorded.png").write_bytes(b"never saved through the engine")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="unrecorded.png")
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS

    @pytest.mark.asyncio
    async def test_unknown_record_id(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE, record_id="20000101T000000000000Z-00000000")
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.RECORD_NOT_FOUND

    @pytest.mark.parametrize("macro_path", ["", "{no_such_directory}/a.png"], ids=["empty", "unknown-macro"])
    @pytest.mark.asyncio
    async def test_unresolvable_location(self, manager: ProvenanceQueryManager, macro_path: str) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=macro_path)
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.PATH_UNRESOLVABLE

    @pytest.mark.asyncio
    async def test_dot_dot_cannot_reach_records_outside_the_mirror(
        self, manager: ProvenanceQueryManager, store: Path
    ) -> None:
        # Un-normalized, '../x.png' would compute the record folder `by-path/../x.png`, a sibling of
        # `by-path/` inside the store.
        _add_record(store, "../x.png", "20261205T000000000000Z-00000000")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="../x.png")
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS


class TestGetProvenancePayload:
    @pytest.mark.asyncio
    async def test_returns_the_serialized_node(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_payload_request(GetProvenancePayloadRequest(macro_path=_MADE_IMAGE))

        assert isinstance(result, GetProvenancePayloadResultSuccess)
        assert result.record_id == _MADE_IMAGE_RECORD_ID
        assert result.payload.serialized_node is not None
        assert result.payload.serialized_node.format == SERIALIZED_NODE_FORMAT

    @pytest.mark.asyncio
    async def test_returns_the_embedded_workflow(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_payload_request(
            GetProvenancePayloadRequest(macro_path="{outputs}/audio/tone_v001.wav")
        )

        assert isinstance(result, GetProvenancePayloadResultSuccess)
        assert result.payload.serialized_workflow is not None
        assert result.payload.serialized_workflow.workflow_file_content

    @pytest.mark.asyncio
    async def test_unknown_record_id(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_payload_request(
            GetProvenancePayloadRequest(macro_path=_MADE_IMAGE, record_id="20000101T000000000000Z-00000000")
        )

        assert isinstance(result, GetProvenancePayloadResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.RECORD_NOT_FOUND


class TestListProvenanceRecordsForArtifact:
    @pytest.mark.asyncio
    async def test_lists_history_newest_first(self, manager: ProvenanceQueryManager, store: Path) -> None:
        _add_record(store, _MADE_IMAGE, "20261205T000000000000Z-00000000")

        result = await manager.on_list_provenance_records_for_artifact_request(
            ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE)
        )

        assert isinstance(result, ListProvenanceRecordsForArtifactResultSuccess)
        assert [record.record_id for record in result.records] == [
            "20261205T000000000000Z-00000000",
            _MADE_IMAGE_RECORD_ID,
        ]

    @pytest.mark.asyncio
    async def test_skips_unreadable_and_newer_records(
        self, manager: ProvenanceQueryManager, store: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _add_record(store, _MADE_IMAGE, "20261206T000000000000Z-00000000", schema_version="2.0.0")
        broken = store / "by-path" / _MADE_IMAGE / "20261207T000000000000Z-00000000.yaml"
        broken.write_text("record_id: [unclosed", encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await manager.on_list_provenance_records_for_artifact_request(
                ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE)
            )

        assert isinstance(result, ListProvenanceRecordsForArtifactResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]
        assert "written by a newer release" in caplog.text
        assert "skipping unreadable record" in caplog.text

    @pytest.mark.asyncio
    async def test_no_records_is_an_empty_history(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_list_provenance_records_for_artifact_request(
            ListProvenanceRecordsForArtifactRequest(macro_path="outputs/nothing.png")
        )

        assert isinstance(result, ListProvenanceRecordsForArtifactResultSuccess)
        assert result.records == []


class TestListProvenanceRecordsForHash:
    @pytest.mark.asyncio
    async def test_lists_records_for_the_hash(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]

    @pytest.mark.asyncio
    async def test_unknown_hash_has_no_records(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash="blake2b-256:" + "0" * 64)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert result.records == []

    @pytest.mark.parametrize("content_hash", ["not-a-hash", "blake2b-256:../../../etc/passwd"])
    @pytest.mark.asyncio
    async def test_invalid_hash(self, manager: ProvenanceQueryManager, content_hash: str) -> None:
        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=content_hash)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.INVALID_CONTENT_HASH

    @pytest.mark.asyncio
    async def test_follows_an_absolute_pointer_to_a_record_outside_the_store(
        self, manager: ProvenanceQueryManager, workspace: Path, store: Path
    ) -> None:
        # A project whose macro puts records outside the store gets absolute pointers from the writer.
        record_id = "20261205T000000000000Z-00000000"
        outside = _add_record(store, _MADE_IMAGE, record_id)
        moved = workspace / "elsewhere" / outside.name
        moved.parent.mkdir()
        outside.rename(moved)
        pointer = ByHashPointer(record=moved.as_posix(), artifact_path="{outputs}/images/made_image_v001.png")
        (store / _MADE_IMAGE_POINTER_DIR / moved.name).write_text(dump_pointer_yaml(pointer), encoding="utf-8")

        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [record_id, _MADE_IMAGE_RECORD_ID]

    @pytest.mark.asyncio
    async def test_skips_a_pointer_to_a_file_that_is_not_a_record(
        self, manager: ProvenanceQueryManager, workspace: Path, store: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (workspace / "notes.yaml").write_text("just: notes\n", encoding="utf-8")
        pointer = ByHashPointer(record="../notes.yaml", artifact_path="{outputs}/x.png")
        (store / _MADE_IMAGE_POINTER_DIR / "20261205T000000000000Z-00000000.yaml").write_text(
            dump_pointer_yaml(pointer), encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await manager.on_list_provenance_records_for_hash_request(
                ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
            )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]
        assert "unreadable record" in caplog.text


_OTHER_MACHINE_RECORD_ID = "20261206T000000000000Z-0000000a"
_OTHER_MACHINE_SAVED_PATH = "D:/renders/made_image_v001.png"
# The saved path as the checkpoint is asked about it, in this platform's spelling.
_OTHER_MACHINE_ASKED_PATH = os.path.normpath(_OTHER_MACHINE_SAVED_PATH)


def _add_other_machine_record(store: Path) -> None:
    """Write a record of the made image's bytes saved on another computer outside every project, as the writer would."""
    record = load_record_yaml((store / _MADE_IMAGE_RECORD).read_text(encoding="utf-8"))
    artifact = record.artifact.model_copy(
        update={"path_at_save": _OTHER_MACHINE_SAVED_PATH, "machine": "render-box", "macro_path": None}
    )
    record = record.model_copy(update={"record_id": _OTHER_MACHINE_RECORD_ID, "artifact": artifact})
    record_relative = f"{OTHER_MACHINES_DIR_NAME}/{_OTHER_MACHINE_RECORD_ID}.yaml"
    (store / OTHER_MACHINES_DIR_NAME).mkdir()
    (store / record_relative).write_text(dump_record_yaml(record), encoding="utf-8")
    pointer = ByHashPointer(record=record_relative, artifact_path=_OTHER_MACHINE_SAVED_PATH)
    (store / _MADE_IMAGE_POINTER_DIR / f"{_OTHER_MACHINE_RECORD_ID}.yaml").write_text(
        dump_pointer_yaml(pointer), encoding="utf-8"
    )


class TestRecordsFromOtherMachines:
    @pytest.mark.asyncio
    async def test_hash_listing_finds_a_record_saved_on_another_computer(
        self, manager: ProvenanceQueryManager, store: Path
    ) -> None:
        _add_other_machine_record(store)

        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [(record.record_id, record.artifact.machine) for record in result.records] == [
            (_OTHER_MACHINE_RECORD_ID, "render-box"),
            (_MADE_IMAGE_RECORD_ID, None),
        ]

    @pytest.mark.asyncio
    async def test_its_saved_path_is_checked(
        self,
        manager: ProvenanceQueryManager,
        store: Path,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
    ) -> None:
        _add_other_machine_record(store)
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, _OTHER_MACHINE_ASKED_PATH))

        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED

    @pytest.mark.asyncio
    async def test_the_inventory_leaves_it_out(self, manager: ProvenanceQueryManager, store: Path) -> None:
        _add_other_machine_record(store)

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert len(result.artifacts) == 4  # noqa: PLR2004
        assert all(artifact.record_count == 1 for artifact in result.artifacts)


class TestListProvenancedArtifacts:
    @pytest.mark.asyncio
    async def test_inventories_the_store_by_kind_then_path(
        self, manager: ProvenanceQueryManager, engine: Engine, workspace: Path
    ) -> None:
        engine.artifact_manager.on_handle_register_artifact_provider_request(
            RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider)
        )
        # Registering a provider reloads the config, which resets the workspace.
        engine.config_manager.workspace_path = workspace

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert [(a.macro_path, a.artifact_kind, a.record_count) for a in result.artifacts] == [
            ("{outputs}/images/edited_image_v001.png", "image", 1),
            ("{outputs}/images/made_image_v001.png", "image", 1),
            ("{outputs}/audio/tone_v001.wav", None, 1),
            ("{outputs}/videos/made_video_v001.mp4", None, 1),
        ]

    @pytest.mark.asyncio
    async def test_counts_records_and_names_the_latest(self, manager: ProvenanceQueryManager, store: Path) -> None:
        _add_record(store, _MADE_IMAGE, "20261205T000000000000Z-00000000")

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        made = next(a for a in result.artifacts if a.file_name == "made_image_v001.png")
        assert made.record_count == 2  # noqa: PLR2004
        assert made.latest_record_id == "20261205T000000000000Z-00000000"

    @pytest.mark.asyncio
    async def test_empty_store(self, manager: ProvenanceQueryManager, store: Path) -> None:
        shutil.rmtree(store)

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert result.artifacts == []

    @pytest.mark.parametrize(
        ("macro", "moved_folder"),
        [
            # Outside the store: the writer's pointer is absolute.
            ("{outputs}/.provenance/{source_file_name}/{provenance_record_id}.yaml", "outputs/.provenance"),
            # Under by-path/ without the mirrored folders, which the default layout would read as another file.
            (
                "{griptape-nodes-provenance}/by-path/{source_file_name}/{provenance_record_id}.yaml",
                f"{_STORE_DIR}/by-path",
            ),
        ],
        ids=["outside-the-store", "flat-under-by-path"],
    )
    @pytest.mark.asyncio
    async def test_records_a_project_macro_moved_are_listed_under_their_file(  # noqa: PLR0913, PLR0917
        self,
        engine: Engine,
        workspace: Path,
        store: Path,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
        macro: str,
        moved_folder: str,
    ) -> None:
        moved_record = workspace / moved_folder / "made_image_v001.png" / f"{_MADE_IMAGE_RECORD_ID}.yaml"
        moved_record.parent.mkdir(parents=True)
        (store / _MADE_IMAGE_RECORD).rename(moved_record)
        _point_at(store, moved_record, "{outputs}/images/made_image_v001.png")
        hook = _answer_situation_macro(engine, macro)
        # Refusing the made image must take it out of the list, so the checkpoint is asked about the right file.
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(workspace / _EDITED_IMAGE)))

        engine.event_manager.add_pre_dispatch_hook(hook)
        try:
            listed = await engine.ahandle_request(ListProvenancedArtifactsRequest())
            denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(workspace / _MADE_IMAGE)))
            refused = await engine.ahandle_request(ListProvenancedArtifactsRequest())
        finally:
            engine.event_manager.remove_pre_dispatch_hook(hook)

        assert isinstance(listed, ListProvenancedArtifactsResultSuccess)
        made = next(a for a in listed.artifacts if a.file_name == "made_image_v001.png")
        assert (made.macro_path, made.record_count, made.latest_record_id) == (
            "{outputs}/images/made_image_v001.png",
            1,
            _MADE_IMAGE_RECORD_ID,
        )
        assert isinstance(refused, ListProvenancedArtifactsResultSuccess)
        assert "made_image_v001.png" not in {a.file_name for a in refused.artifacts}

    @pytest.mark.asyncio
    async def test_a_pointer_name_another_workflow_reads_differently_falls_back_to_the_folder(
        self,
        manager: ProvenanceQueryManager,
        workspace: Path,
        store: Path,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
    ) -> None:
        # Where `{outputs}` is inside each workflow's folder, the saving workflow's name for the file
        # resolves to another file here; the default layout's folder still names the right one.
        _point_at(store, store / _MADE_IMAGE_RECORD, "{outputs}/somewhere_else/made_image_v001.png")
        # The records are that file's, so refusing the file the pointer's name resolves to here doesn't hide them.
        denied_subjects.add(
            (CheckpointSubjectType.ARTIFACT, str(workspace / "outputs/somewhere_else/made_image_v001.png"))
        )

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        made = next(a for a in result.artifacts if a.file_name == "made_image_v001.png")
        assert made.macro_path == "{outputs}/images/made_image_v001.png"

    @pytest.mark.asyncio
    async def test_a_folder_no_file_is_placed_in_is_checked_as_the_folder(
        self, engine: Engine, store: Path, denied_subjects: set[tuple[CheckpointSubjectType, str]]
    ) -> None:
        loose_record = store / "loose" / f"{_MADE_IMAGE_RECORD_ID[:-1]}1.yaml"
        loose_record.parent.mkdir()
        loose_record.write_text((store / _MADE_IMAGE_RECORD).read_text(encoding="utf-8"), encoding="utf-8")
        _point_at(store, loose_record, "{outputs}/images/made_image_v001.png")

        listed = await engine.ahandle_request(ListProvenancedArtifactsRequest())
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(loose_record.parent)))
        refused = await engine.ahandle_request(ListProvenancedArtifactsRequest())

        assert isinstance(listed, ListProvenancedArtifactsResultSuccess)
        assert sorted(a.record_count for a in listed.artifacts if a.file_name == "made_image_v001.png") == [1, 1]
        assert isinstance(refused, ListProvenancedArtifactsResultSuccess)
        assert [a.file_name for a in refused.artifacts].count("made_image_v001.png") == 1

    @pytest.mark.parametrize(
        "refused_file",
        ["outputs/elsewhere/made_image_v001.png", _MADE_IMAGE],
        ids=["the-pointers-file", "the-by-path-layouts-file"],
    )
    @pytest.mark.asyncio
    async def test_a_folder_the_project_no_longer_places_is_left_out_when_its_file_is_refused(
        self,
        engine: Engine,
        workspace: Path,
        store: Path,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
        refused_file: str,
    ) -> None:
        # After the project's macro changes, no file is placed in the old by-path/ folder, but the entry still names one.
        # The pointer names a file in another folder, so the folder could be for either file.
        _point_at(store, store / _MADE_IMAGE_RECORD, "{outputs}/elsewhere/made_image_v001.png")
        hook = _answer_situation_macro(
            engine, "{griptape-nodes-provenance}/v2/{source_file_name}/{provenance_record_id}.yaml"
        )
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(workspace / refused_file)))

        engine.event_manager.add_pre_dispatch_hook(hook)
        try:
            result = await engine.ahandle_request(ListProvenancedArtifactsRequest())
        finally:
            engine.event_manager.remove_pre_dispatch_hook(hook)

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert "made_image_v001.png" not in {a.file_name for a in result.artifacts}
        assert len(result.artifacts) == 3  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_a_pointer_to_a_missing_or_unnamed_record_lists_nothing(
        self, manager: ProvenanceQueryManager, workspace: Path, store: Path
    ) -> None:
        _point_at(store, store / "by-path" / "gone.png" / "20261205T000000000000Z-00000000.yaml", "{outputs}/gone.png")
        (workspace / "notes.yaml").write_text("just: notes\n", encoding="utf-8")
        pointer = ByHashPointer(record="../notes.yaml", artifact_path="{outputs}/notes.png")
        (store / _MADE_IMAGE_POINTER_DIR / "20261205T000000000000Z-00000001.yaml").write_text(
            dump_pointer_yaml(pointer), encoding="utf-8"
        )

        result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert len(result.artifacts) == 4  # noqa: PLR2004


class TestInventoryGuessesQuietly:
    @pytest.mark.parametrize(
        "pointer_location",
        ["{no_such_directory}/images/made_image_v001.png", "{workflow_dir}/outputs/images/made_image_v001.png"],
        ids=["unknown-directory", "workflow-dir-without-a-workflow"],
    )
    @pytest.mark.asyncio
    async def test_a_pointer_this_project_cannot_resolve_logs_no_error(
        self,
        manager: ProvenanceQueryManager,
        store: Path,
        caplog: pytest.LogCaptureFixture,
        pointer_location: str,
    ) -> None:
        # An error log is shown to the artist; a pointer from another project is expected, and the folder still names the file.
        _point_at(store, store / _MADE_IMAGE_RECORD, pointer_location)

        with caplog.at_level(logging.DEBUG, logger="griptape_nodes"):
            result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        made = next(a for a in result.artifacts if a.file_name == "made_image_v001.png")
        assert made.macro_path == "{outputs}/images/made_image_v001.png"
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_project_macro_this_project_cannot_resolve_logs_no_error(
        self,
        engine: Engine,
        store: Path,  # noqa: ARG002 - holds the records the inventory lists
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        hook = _answer_situation_macro(engine, "{no_such_directory}/{source_file_name}/{provenance_record_id}.yaml")

        engine.event_manager.add_pre_dispatch_hook(hook)
        try:
            with caplog.at_level(logging.DEBUG, logger="griptape_nodes"):
                result = await engine.ahandle_request(ListProvenancedArtifactsRequest())
        finally:
            engine.event_manager.remove_pre_dispatch_hook(hook)

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert "made_image_v001.png" in {a.file_name for a in result.artifacts}
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


def _answer_situation_macro(
    engine: Engine, macro: str
) -> Callable[[RequestPayload, ResultContext], ResultPayload | None]:
    """A pre-dispatch hook answering the provenance situation with `macro`, as a project that customized it would."""
    current = engine.handle_request(GetSituationRequest(situation_name=BuiltInSituation.SAVE_ARTIFACT_PROVENANCE))
    assert isinstance(current, GetSituationResultSuccess)
    moved = current.situation.model_copy(update={"macro": macro})

    def answer_moved(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
        if not isinstance(request, GetSituationRequest):
            return None
        return GetSituationResultSuccess(situation=moved, result_details="Moved for the test.")

    return answer_moved


_DENIED_REQUESTS: list[tuple[RequestPayload, type, CheckpointSubjectType, Callable[[Path], str]]] = [
    (
        GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE),
        GetProvenanceForArtifactResultFailure,
        CheckpointSubjectType.ARTIFACT,
        lambda workspace: str(workspace / _MADE_IMAGE),
    ),
    (
        GetProvenancePayloadRequest(macro_path=_MADE_IMAGE),
        GetProvenancePayloadResultFailure,
        CheckpointSubjectType.ARTIFACT,
        lambda workspace: str(workspace / _MADE_IMAGE),
    ),
    (
        ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE),
        ListProvenanceRecordsForArtifactResultFailure,
        CheckpointSubjectType.ARTIFACT,
        lambda workspace: str(workspace / _MADE_IMAGE),
    ),
    (
        ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH),
        ListProvenanceRecordsForHashResultFailure,
        CheckpointSubjectType.CONTENT_HASH,
        lambda _workspace: _MADE_IMAGE_HASH,
    ),
    (
        ListProvenancedArtifactsRequest(),
        ListProvenancedArtifactsResultFailure,
        CheckpointSubjectType.PROVENANCE_STORE,
        lambda workspace: str(workspace / _STORE_DIR),
    ),
]


class TestAuthorizationCheckpoint:
    @pytest.mark.parametrize(
        ("request_payload", "failure_type", "subject_type", "subject_id"),
        _DENIED_REQUESTS,
        ids=[type(request).__name__ for request, *_ in _DENIED_REQUESTS],
    )
    @pytest.mark.asyncio
    async def test_denying_hook_blocks_the_read(  # noqa: PLR0913, PLR0917
        self,
        engine: Engine,
        workspace: Path,
        checkpoints: list[AuthorizationCheckpoint],
        request_payload: RequestPayload,
        failure_type: type,
        subject_type: CheckpointSubjectType,
        subject_id: Callable[[Path], str],
    ) -> None:
        result = await engine.ahandle_request(request_payload)

        assert isinstance(result, failure_type)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED  # type: ignore[attr-defined]
        assert _DENIAL_DETAIL in str(result.result_details)
        assert subject_id(workspace) in str(result.result_details)
        assert checkpoints == [
            AuthorizationCheckpoint(
                action=CheckpointAction.READ_PROVENANCE,
                subject_type=subject_type,
                subject_id=subject_id(workspace),
                attributes={CheckpointAttribute.ID: subject_id(workspace)},
            )
        ]

    @pytest.mark.parametrize(
        "request_payload", [request for request, *_ in _DENIED_REQUESTS], ids=lambda r: type(r).__name__
    )
    @pytest.mark.asyncio
    async def test_no_hook_allows_the_read(
        self,
        engine: Engine,
        workspace: Path,  # noqa: ARG002
        request_payload: RequestPayload,
    ) -> None:
        result = await engine.ahandle_request(request_payload)

        assert result.succeeded()

    @pytest.mark.asyncio
    async def test_raising_hook_blocks_the_read(self, engine: Engine, workspace: Path) -> None:  # noqa: ARG002
        def broken(_checkpoint: AuthorizationCheckpoint) -> CheckpointDenial | None:
            msg = "policy service unreachable"
            raise RuntimeError(msg)

        engine.event_manager.add_authorization_hook(broken)
        try:
            result = await engine.ahandle_request(GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE))
        finally:
            engine.event_manager.remove_authorization_hook(broken)

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED

    @pytest.mark.usefixtures("workspace")
    @pytest.mark.asyncio
    async def test_input_errors_come_before_the_checkpoint(
        self, engine: Engine, checkpoints: list[AuthorizationCheckpoint]
    ) -> None:
        unresolvable = await engine.ahandle_request(GetProvenanceForArtifactRequest(macro_path=""))
        invalid_hash = await engine.ahandle_request(ListProvenanceRecordsForHashRequest(content_hash="nope"))

        assert isinstance(unresolvable, GetProvenanceForArtifactResultFailure)
        assert unresolvable.failure_reason == ProvenanceQueryFailureReason.PATH_UNRESOLVABLE
        assert isinstance(invalid_hash, ListProvenanceRecordsForHashResultFailure)
        assert invalid_hash.failure_reason == ProvenanceQueryFailureReason.INVALID_CONTENT_HASH
        assert checkpoints == []


_COPY_REQUESTS: list[tuple[RequestPayload, type]] = [
    (GetProvenanceForArtifactRequest(macro_path="copy.png"), GetProvenanceForArtifactResultFailure),
    (GetProvenancePayloadRequest(macro_path="copy.png"), GetProvenancePayloadResultFailure),
    (ListProvenanceRecordsForArtifactRequest(macro_path="copy.png"), ListProvenanceRecordsForArtifactResultFailure),
]


class TestRecordsFoundByContents:
    """Records reached through a file's hash belong to the file they were saved for, and are checked as such."""

    @pytest.mark.parametrize(
        ("request_payload", "failure_type"), _COPY_REQUESTS, ids=[type(r).__name__ for r, _ in _COPY_REQUESTS]
    )
    @pytest.mark.parametrize(
        "denied",
        [
            (CheckpointSubjectType.ARTIFACT, _MADE_IMAGE_SAVED_PATH),
            (CheckpointSubjectType.CONTENT_HASH, _MADE_IMAGE_HASH),
        ],
        ids=["saved-path-denied", "hash-denied"],
    )
    @pytest.mark.asyncio
    async def test_a_copy_does_not_reach_denied_records(  # noqa: PLR0913, PLR0917
        self,
        engine: Engine,
        workspace: Path,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
        request_payload: RequestPayload,
        failure_type: type,
        denied: tuple[CheckpointSubjectType, str],
    ) -> None:
        shutil.copy(workspace / _MADE_IMAGE, workspace / "copy.png")
        denied_subjects.add(denied)

        result = await engine.ahandle_request(request_payload)

        assert isinstance(result, failure_type)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED  # type: ignore[attr-defined]
        assert _DENIAL_DETAIL in str(result.result_details)

    @pytest.mark.asyncio
    async def test_a_copy_reaches_records_the_checkpoint_allows(
        self, engine: Engine, workspace: Path, denied_subjects: set[tuple[CheckpointSubjectType, str]]
    ) -> None:
        shutil.copy(workspace / _MADE_IMAGE, workspace / "copy.png")
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(workspace / _EDITED_IMAGE)))

        result = await engine.ahandle_request(GetProvenancePayloadRequest(macro_path="copy.png"))

        assert isinstance(result, GetProvenancePayloadResultSuccess)
        assert result.record_id == _MADE_IMAGE_RECORD_ID

    @pytest.mark.usefixtures("workspace")
    @pytest.mark.asyncio
    async def test_hash_listing_checks_each_records_saved_path(
        self, engine: Engine, denied_subjects: set[tuple[CheckpointSubjectType, str]]
    ) -> None:
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, _MADE_IMAGE_SAVED_PATH))

        result = await engine.ahandle_request(ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH))

        assert isinstance(result, ListProvenanceRecordsForHashResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED


class TestCallersWorkflow:
    """A node's request resolves its locations for the node's workflow, so `{outputs}` is that workflow's folder."""

    @pytest.fixture
    def shot_workflow(self, engine: Engine, workspace: Path) -> Iterator[WorkflowRuntime]:
        """An open workflow working in `<workspace>/shots`, beside nothing else."""
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        shots = workspace / "shots"
        shots.mkdir()
        entry = engine.workflow_registry.register_unsaved(shots.name, str(shots), listed=False)
        yield engine.open_workflow(entry.workflow_id)
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))

    def test_every_request_takes_the_callers_workflow(self, engine: Engine) -> None:
        scopes = {
            request_type: engine.event_manager.get_scope_for_request_type(request_type)
            for request_type in (type(request) for request, *_ in _DENIED_REQUESTS)
        }

        assert set(scopes.values()) == {RequestScope.OPTIONAL_WORKFLOW}

    @pytest.mark.asyncio
    async def test_outputs_macro_finds_the_workflows_own_file(
        self, engine: Engine, workspace: Path, store: Path, shot_workflow: WorkflowRuntime
    ) -> None:
        shot_image = "shots/outputs/images/made_image_v001.png"
        shot_record_id = "20261205T000000000000Z-00000000"
        _add_record(store, shot_image, shot_record_id)
        (workspace / shot_image).parent.mkdir(parents=True)
        shutil.copy(workspace / _MADE_IMAGE, workspace / shot_image)

        result = await engine.ahandle_request(
            GetProvenanceForArtifactRequest(macro_path="{outputs}/images/made_image_v001.png"),
            result_context=ResultContext(open_workflow_id=shot_workflow.workflow_id),
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.record.record_id == shot_record_id
        assert result.matched_by == ProvenanceMatchOrigin.PATH


_NEEDS_FIFO = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes need a POSIX filesystem")


class TestStoreFilesThatAreNotRecords:
    """A file in the store that isn't a record is skipped. A pipe is not read at all: a read with no writer never returns."""

    @pytest.mark.asyncio
    async def test_skips_a_record_nested_too_deeply_to_parse(
        self, manager: ProvenanceQueryManager, store: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        nested = "[" * 5000 + "]" * 5000
        (store / "by-path" / _MADE_IMAGE / "20261205T000000000000Z-00000000.yaml").write_text(nested, encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await manager.on_get_provenance_for_artifact_request(
                GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
            )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.record.record_id == _MADE_IMAGE_RECORD_ID
        assert "unreadable record" in caplog.text

    @pytest.mark.asyncio
    async def test_a_yaml_file_not_named_for_a_record_is_not_one(
        self, manager: ProvenanceQueryManager, store: Path
    ) -> None:
        # A hand-kept copy of the old record sorts above every record id, so it must not read as the latest.
        record_dir = store / "by-path" / _MADE_IMAGE
        (record_dir / "backup.yaml").write_text(
            (store / _MADE_IMAGE_RECORD).read_text(encoding="utf-8"), encoding="utf-8"
        )
        newer_id = "20261210T000000000000Z-00000000"
        _add_record(store, _MADE_IMAGE, newer_id)

        latest = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
        )
        listed = await manager.on_list_provenance_records_for_artifact_request(
            ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE)
        )
        inventory = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())

        assert isinstance(latest, GetProvenanceForArtifactResultSuccess)
        assert latest.record.record_id == newer_id
        assert isinstance(listed, ListProvenanceRecordsForArtifactResultSuccess)
        assert [record.record_id for record in listed.records] == [newer_id, _MADE_IMAGE_RECORD_ID]
        assert isinstance(inventory, ListProvenancedArtifactsResultSuccess)
        made = next(a for a in inventory.artifacts if a.file_name == "made_image_v001.png")
        assert (made.record_count, made.latest_record_id) == (2, newer_id)

    @pytest.mark.asyncio
    async def test_a_name_too_long_for_the_filesystem_has_no_records(self, manager: ProvenanceQueryManager) -> None:
        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path="outputs/" + "a" * 300 + ".png")
        )

        assert isinstance(result, GetProvenanceForArtifactResultFailure)
        assert result.failure_reason == ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS

    @pytest.mark.parametrize(
        "target",
        ["/" + "a" * 300 + "/20261205T000000000000Z-00000000.yaml", "/missing/20261205T000000000000Z-00000000.yaml"],
        ids=["name-too-long", "missing"],
    )
    @pytest.mark.asyncio
    async def test_skips_a_pointer_to_a_record_that_cannot_be_there(
        self, manager: ProvenanceQueryManager, store: Path, target: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        pointer = ByHashPointer(record=target, artifact_path="{outputs}/images/made_image_v001.png")
        pointer_file = store / _MADE_IMAGE_POINTER_DIR / "20261205T000000000000Z-00000000.yaml"
        pointer_file.write_text(dump_pointer_yaml(pointer), encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = await manager.on_list_provenance_records_for_hash_request(
                ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
            )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]
        # A pointer left behind by a deleted record is routine, not a warning about a pipe or device.
        assert "not a regular file" not in caplog.text

    @_NEEDS_FIFO
    @pytest.mark.asyncio
    async def test_skips_a_record_that_is_a_pipe(self, manager: ProvenanceQueryManager, store: Path) -> None:
        os.mkfifo(store / "by-path" / _MADE_IMAGE / "20261205T000000000000Z-00000000.yaml")

        result = await manager.on_get_provenance_for_artifact_request(
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
        )

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.record.record_id == _MADE_IMAGE_RECORD_ID

    @_NEEDS_FIFO
    @pytest.mark.asyncio
    async def test_skips_a_pointer_that_is_a_pipe_or_leads_to_one(
        self, manager: ProvenanceQueryManager, workspace: Path, store: Path
    ) -> None:
        pointer_dir = store / _MADE_IMAGE_POINTER_DIR
        os.mkfifo(pointer_dir / "20261205T000000000000Z-00000000.yaml")
        os.mkfifo(workspace / "pipe.yaml")
        pointer = ByHashPointer(record=(workspace / "pipe.yaml").as_posix(), artifact_path="{outputs}/x.png")
        (pointer_dir / "20261206T000000000000Z-00000000.yaml").write_text(dump_pointer_yaml(pointer), encoding="utf-8")

        result = await manager.on_list_provenance_records_for_hash_request(
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
        )

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]


class TestRecordsFoundByPath:
    @pytest.mark.parametrize(
        ("request_payload", "failure_type"),
        [
            (GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE), GetProvenanceForArtifactResultFailure),
            (GetProvenancePayloadRequest(macro_path=_MADE_IMAGE), GetProvenancePayloadResultFailure),
            (
                ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE),
                ListProvenanceRecordsForArtifactResultFailure,
            ),
        ],
        ids=lambda value: getattr(value, "__name__", type(value).__name__),
    )
    @pytest.mark.usefixtures("workspace")
    @pytest.mark.asyncio
    async def test_a_records_saved_path_is_checked_on_a_path_match(
        self,
        engine: Engine,
        denied_subjects: set[tuple[CheckpointSubjectType, str]],
        request_payload: RequestPayload,
        failure_type: type,
    ) -> None:
        # Another spelling of a refused file (a different case on macOS or Windows) opens the same record
        # folder, so the record's own saved path is what the checkpoint must refuse.
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, _MADE_IMAGE_SAVED_PATH))

        result = await engine.ahandle_request(request_payload)

        assert isinstance(result, failure_type)
        assert result.failure_reason == ProvenanceQueryFailureReason.NOT_AUTHORIZED  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_the_inventory_leaves_out_refused_files(
        self, engine: Engine, workspace: Path, denied_subjects: set[tuple[CheckpointSubjectType, str]]
    ) -> None:
        denied_subjects.add((CheckpointSubjectType.ARTIFACT, str(workspace / _EDITED_IMAGE)))

        result = await engine.ahandle_request(ListProvenancedArtifactsRequest())

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        listed = {artifact.file_name for artifact in result.artifacts}
        assert listed == {"made_image_v001.png", "made_video_v001.mp4", "tone_v001.wav"}


class TestReadsLikeTheWriter:
    @pytest.fixture
    def moved_store(self, store: Path, tmp_path: Path) -> Path:
        """The provenance store, moved out of the workspace to where only a hook would send a reader."""
        moved_store = tmp_path / "moved-store"
        store.rename(moved_store)
        return moved_store

    @pytest.mark.asyncio
    async def test_a_hooked_situation_moves_where_records_are_read(
        self, manager: ProvenanceQueryManager, engine: Engine, store: Path
    ) -> None:
        # The writer asks for the situation through dispatch, so a hook that answers it moves where records go.
        current = engine.handle_request(GetSituationRequest(situation_name=BuiltInSituation.SAVE_ARTIFACT_PROVENANCE))
        assert isinstance(current, GetSituationResultSuccess)
        moved = current.situation.model_copy(
            update={"macro": "{griptape-nodes-provenance}/moved/{source_file_name}/{provenance_record_id}.yaml"}
        )
        moved_record = store / "moved" / "made_image_v001.png" / f"{_MADE_IMAGE_RECORD_ID}.yaml"
        moved_record.parent.mkdir(parents=True)
        (store / _MADE_IMAGE_RECORD).rename(moved_record)

        def answer_moved(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
            if not isinstance(request, GetSituationRequest):
                return None
            return GetSituationResultSuccess(situation=moved, result_details="Moved for the test.")

        engine.event_manager.add_pre_dispatch_hook(answer_moved)
        try:
            result = await manager.on_get_provenance_for_artifact_request(
                GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE)
            )
        finally:
            engine.event_manager.remove_pre_dispatch_hook(answer_moved)

        assert isinstance(result, GetProvenanceForArtifactResultSuccess)
        assert result.matched_by == ProvenanceMatchOrigin.PATH
        assert result.record_path == str(moved_record)

    @pytest.mark.asyncio
    async def test_a_hooked_store_macro_moves_where_records_are_read(
        self, manager: ProvenanceQueryManager, engine: Engine, moved_store: Path
    ) -> None:
        def answer_moved(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
            if not isinstance(request, GetPathForMacroRequest):
                return None
            if request.parsed_macro.template != "{griptape-nodes-provenance}":
                return None
            return GetPathForMacroResultSuccess(
                resolved_path=moved_store, absolute_path=moved_store, result_details="Moved for the test."
            )

        engine.event_manager.add_pre_dispatch_hook(answer_moved)
        try:
            result = await manager.on_list_provenance_records_for_hash_request(
                ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH)
            )
        finally:
            engine.event_manager.remove_pre_dispatch_hook(answer_moved)

        assert isinstance(result, ListProvenanceRecordsForHashResultSuccess)
        assert [record.record_id for record in result.records] == [_MADE_IMAGE_RECORD_ID]

    @pytest.mark.asyncio
    async def test_a_hooked_project_mapping_names_inventory_entries(
        self, manager: ProvenanceQueryManager, engine: Engine
    ) -> None:
        def answer_mapped(request: RequestPayload, _context: ResultContext) -> ResultPayload | None:
            if not isinstance(request, AttemptMapAbsolutePathToProjectRequest):
                return None
            return AttemptMapAbsolutePathToProjectResultSuccess(
                mapped_path=f"{{hooked}}/{request.absolute_path.name}", result_details="Mapped for the test."
            )

        engine.event_manager.add_pre_dispatch_hook(answer_mapped)
        try:
            result = await manager.on_list_provenanced_artifacts_request(ListProvenancedArtifactsRequest())
        finally:
            engine.event_manager.remove_pre_dispatch_hook(answer_mapped)

        assert isinstance(result, ListProvenancedArtifactsResultSuccess)
        assert sorted(artifact.macro_path for artifact in result.artifacts) == [
            "{hooked}/edited_image_v001.png",
            "{hooked}/made_image_v001.png",
            "{hooked}/made_video_v001.mp4",
            "{hooked}/tone_v001.wav",
        ]


class TestLongPathForm:
    """On Windows a deep record is reached only through its long-path form, as the writer reaches it."""

    @pytest.fixture
    def asked_store(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """A store path the OS can't open directly; only its long-path form ("io form") leads to the real store."""
        asked_store = Path("/long-form")

        def io_form(path: str | Path) -> Path:
            return store / Path(path).relative_to(asked_store)

        monkeypatch.setattr(provenance_query_manager, "canonicalize_for_io", io_form)
        return asked_store

    def test_the_inventory_walk_names_folders_under_the_store_asked_about(
        self, asked_store: Path, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            provenance_record, "canonicalize_for_io", lambda path: store / Path(path).relative_to(asked_store)
        )

        folders = provenance_query_manager._record_folders(asked_store)

        made = next(folder for folder in folders if folder.record_dir == asked_store / "by-path" / _MADE_IMAGE)
        assert made.record_ids == [_MADE_IMAGE_RECORD_ID]
        assert len(folders) == 4  # noqa: PLR2004

    def test_an_artifact_is_hashed_through_its_long_path_form(self, asked_store: Path, store: Path) -> None:
        (store / "made.png").write_bytes(b"made")

        assert provenance_query_manager._hash_regular_file(asked_store / "made.png") is not None


class TestReadsOffTheEventLoop:
    """Records can run to hundreds of KB, so each is read on a worker thread, never on the event loop."""

    @pytest.fixture
    def loop_reads(self, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
        """Record, for each record read, whether it ran on the event loop's thread."""
        on_loop: list[bool] = []
        read_record_file = provenance_record.read_record_file

        def recording_load(record_file: Path) -> object:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
            return read_record_file(record_file)

        monkeypatch.setattr(provenance_record, "read_record_file", recording_load)
        return on_loop

    @pytest.mark.parametrize(
        "request_payload",
        [
            GetProvenanceForArtifactRequest(macro_path=_MADE_IMAGE),
            GetProvenancePayloadRequest(macro_path=_MADE_IMAGE),
            ListProvenanceRecordsForArtifactRequest(macro_path=_MADE_IMAGE),
            ListProvenanceRecordsForHashRequest(content_hash=_MADE_IMAGE_HASH),
        ],
        ids=lambda request: type(request).__name__,
    )
    @pytest.mark.asyncio
    async def test_records_are_read_off_the_event_loop(
        self, manager: ProvenanceQueryManager, loop_reads: list[bool], request_payload: RequestPayload
    ) -> None:
        handler = {
            GetProvenanceForArtifactRequest: manager.on_get_provenance_for_artifact_request,
            GetProvenancePayloadRequest: manager.on_get_provenance_payload_request,
            ListProvenanceRecordsForArtifactRequest: manager.on_list_provenance_records_for_artifact_request,
            ListProvenanceRecordsForHashRequest: manager.on_list_provenance_records_for_hash_request,
        }[type(request_payload)]

        result = await handler(request_payload)

        assert result.succeeded()
        assert loop_reads
        assert not any(loop_reads)
