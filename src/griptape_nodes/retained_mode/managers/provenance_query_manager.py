"""Answers the provenance query requests by reading the provenance store.

The store is written by an application's `ArtifactCaptureHook`; this manager only reads it. A file's
records are found through the project's SAVE_ARTIFACT_PROVENANCE situation macro, which places them
in the store's `by-path/` mirror by default, and `by-hash/` pointers lead from a content hash back to
them. The writer leaves one pointer per record whatever the macro says, so the inventory is built
from the pointers (see `file_metadata/provenance_record.py` for the format).

Every handler asks the `ReadArtifactProvenance` authorization checkpoint before reading a record,
and fails with `NOT_AUTHORIZED` when a hook denies it. With no hook installed, reads are allowed.
Records belong to the file they were saved for, which may not be the spelling or copy the caller
named, so before returning records the checkpoint is also asked about each record's saved path
(`Artifact`), and for records found by content hash about the hash (`ContentHash`); one denial fails
the whole request. The inventory asks about each file it lists and leaves out the ones refused.

The handlers take the caller's workflow when there is one, so a location such as `{outputs}/hero.png`
resolves to the same file the caller's node saved, in that workflow's folder. Without a workflow,
locations resolve against the workspace root.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from griptape_nodes.common.macro_parser import MacroSyntaxError, ParsedMacro
from griptape_nodes.common.project_templates.situation import BuiltInSituation
from griptape_nodes.files.path_utils import canonicalize_for_io
from griptape_nodes.retained_mode.engine import EngineScoped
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
    ProvenancedArtifactSummary,
    ProvenanceMatchOrigin,
    ProvenanceQueryFailureReason,
)
from griptape_nodes.retained_mode.events.project_events import (
    AttemptMapAbsolutePathToProjectRequest,
    AttemptMapAbsolutePathToProjectResultSuccess,
    GetPathForMacroRequest,
    GetPathForMacroResultSuccess,
    GetSituationRequest,
    GetSituationResultSuccess,
    MacroPath,
)
from griptape_nodes.retained_mode.file_metadata.provenance import hash_file
from griptape_nodes.retained_mode.file_metadata.provenance_record import (
    BY_PATH_DIR_NAME,
    OTHER_MACHINES_DIR_NAME,
    PLACEHOLDER_RECORD_ID,
    LoadedRecord,
    ProvenanceRecord,
    ProvenanceRecordHeader,
    artifact_path_for_mirror,
    by_path_macro_variables,
    hash_hex_from_content_hash,
    is_valid_record_id,
    read_pointers,
    read_records_for_content_hash,
    read_records_in,
)
from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
    AuthorizationCheckpoint,
    CheckpointAction,
    CheckpointAttribute,
    CheckpointSubjectType,
)
from griptape_nodes.retained_mode.request_handlers import handles

if TYPE_CHECKING:
    from griptape_nodes.common.macro_parser.segments import MacroVariables
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.managers.event_manager import EventManager
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

_STORE_ROOT_MACRO = "{griptape-nodes-provenance}"
_DENIED_DEFAULT_REASON = "reading it is not permitted."


@dataclass(frozen=True)
class _RecordFolder:
    """One file's folder of records, found through the store's pointers.

    `record_ids` sort oldest first, which is time order. `artifact_location` is the file the newest
    record is for, as its pointer names it: a macro path such as `{outputs}/hero.png` when the file
    was in the project, otherwise an absolute path.
    """

    record_dir: Path
    record_ids: list[str]
    artifact_location: str


@dataclass(frozen=True)
class _FolderPlacement:
    """Which file a folder of records belongs to, as far as this project can tell.

    `placed` is the file whose records the project's macro puts in the folder, or None when no
    candidate is placed there. `candidates` are every file the folder could be for: the pointer's
    path as this project resolves it, and the file a `by-path/` folder's layout names.
    """

    placed: Path | None
    candidates: list[Path]


@dataclass
class _ArtifactRecords:
    """The records the checkpoint allows for an artifact, newest first, and how they were found.

    `artifact_path` is the resolved file asked about; `live_hash` is its content hash when the lookup read it.
    """

    artifact_path: Path
    records: list[LoadedRecord]
    matched_by: ProvenanceMatchOrigin
    live_hash: str | None = None


@dataclass
class _ArtifactLookupFailure:
    """Why an artifact's records can't be returned: the failure reason, what to name, and the cause in words."""

    failure_reason: ProvenanceQueryFailureReason
    subject: str
    cause: str


class ProvenanceQueryManager(EngineScoped):
    """Handles the read-only provenance query requests."""

    def __init__(self, event_manager: EventManager | None = None, *, engine: Engine | None = None) -> None:
        super().__init__(engine)
        if event_manager is not None:
            event_manager.register_request_handlers(self)

    @handles(GetProvenanceForArtifactRequest)
    async def on_get_provenance_for_artifact_request(
        self, request: GetProvenanceForArtifactRequest, workflow: WorkflowRuntime | None = None
    ) -> GetProvenanceForArtifactResultSuccess | GetProvenanceForArtifactResultFailure:
        """Get the latest (or a specific) record for an artifact, by any path spelling."""
        resolved = await self._artifact_records(request.macro_path, workflow)
        if isinstance(resolved, _ArtifactLookupFailure):
            return GetProvenanceForArtifactResultFailure(
                failure_reason=resolved.failure_reason,
                result_details=f"Attempted to look up provenance for '{resolved.subject}'. Failed because {resolved.cause}",
            )
        if not resolved.records:
            return GetProvenanceForArtifactResultFailure(
                failure_reason=ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS,
                result_details=f"Attempted to look up provenance for '{request.macro_path}'. Failed because no provenance records exist for it.",
            )
        loaded = _select_record(resolved.records, request.record_id)
        if loaded is None:
            return GetProvenanceForArtifactResultFailure(
                failure_reason=ProvenanceQueryFailureReason.RECORD_NOT_FOUND,
                result_details=(
                    f"Attempted to look up provenance record '{request.record_id}' for "
                    f"'{request.macro_path}'. Failed because that record does not exist."
                ),
            )
        is_stale = await self._is_stale(loaded.record, resolved.artifact_path, resolved.live_hash)
        return GetProvenanceForArtifactResultSuccess(
            record=ProvenanceRecordHeader.from_record(loaded.record),
            record_path=str(loaded.path),
            matched_by=resolved.matched_by,
            is_stale=is_stale,
            result_details=f"Found provenance record '{loaded.record.record_id}' for '{request.macro_path}'.",
        )

    @handles(GetProvenancePayloadRequest)
    async def on_get_provenance_payload_request(
        self, request: GetProvenancePayloadRequest, workflow: WorkflowRuntime | None = None
    ) -> GetProvenancePayloadResultSuccess | GetProvenancePayloadResultFailure:
        """Fetch one record's full payload: the explicit opt-in to the weight."""
        resolved = await self._artifact_records(request.macro_path, workflow)
        if isinstance(resolved, _ArtifactLookupFailure):
            return GetProvenancePayloadResultFailure(
                failure_reason=resolved.failure_reason,
                result_details=f"Attempted to fetch a provenance payload for '{resolved.subject}'. Failed because {resolved.cause}",
            )
        if not resolved.records:
            return GetProvenancePayloadResultFailure(
                failure_reason=ProvenanceQueryFailureReason.NO_PROVENANCE_RECORDS,
                result_details=f"Attempted to fetch a provenance payload for '{request.macro_path}'. Failed because no provenance records exist for it.",
            )
        loaded = _select_record(resolved.records, request.record_id)
        if loaded is None:
            return GetProvenancePayloadResultFailure(
                failure_reason=ProvenanceQueryFailureReason.RECORD_NOT_FOUND,
                result_details=(
                    f"Attempted to fetch provenance payload '{request.record_id}' for "
                    f"'{request.macro_path}'. Failed because that record does not exist."
                ),
            )
        return GetProvenancePayloadResultSuccess(
            record_id=loaded.record.record_id,
            payload=loaded.record.payload,
            result_details=f"Fetched the full payload of record '{loaded.record.record_id}'.",
        )

    @handles(ListProvenanceRecordsForArtifactRequest)
    async def on_list_provenance_records_for_artifact_request(
        self, request: ListProvenanceRecordsForArtifactRequest, workflow: WorkflowRuntime | None = None
    ) -> ListProvenanceRecordsForArtifactResultSuccess | ListProvenanceRecordsForArtifactResultFailure:
        """List one artifact's save history, newest first."""
        resolved = await self._artifact_records(request.macro_path, workflow)
        if isinstance(resolved, _ArtifactLookupFailure):
            return ListProvenanceRecordsForArtifactResultFailure(
                failure_reason=resolved.failure_reason,
                result_details=f"Attempted to list provenance for '{resolved.subject}'. Failed because {resolved.cause}",
            )
        return ListProvenanceRecordsForArtifactResultSuccess(
            records=[ProvenanceRecordHeader.from_record(loaded.record) for loaded in resolved.records],
            matched_by=resolved.matched_by,
            result_details=f"Found {len(resolved.records)} provenance record(s) for '{request.macro_path}'.",
        )

    @handles(ListProvenanceRecordsForHashRequest)
    async def on_list_provenance_records_for_hash_request(
        self, request: ListProvenanceRecordsForHashRequest, workflow: WorkflowRuntime | None = None
    ) -> ListProvenanceRecordsForHashResultSuccess | ListProvenanceRecordsForHashResultFailure:
        """List every record for exact content bytes, newest first."""
        try:
            hash_hex_from_content_hash(request.content_hash)
        except ValueError as e:
            return ListProvenanceRecordsForHashResultFailure(
                failure_reason=ProvenanceQueryFailureReason.INVALID_CONTENT_HASH,
                result_details=f"Attempted to list provenance by content hash. Failed due to: {e}",
            )
        denial_reason = self._read_denial_reason(CheckpointSubjectType.CONTENT_HASH, request.content_hash)
        if denial_reason is not None:
            return ListProvenanceRecordsForHashResultFailure(
                failure_reason=ProvenanceQueryFailureReason.NOT_AUTHORIZED,
                result_details=f"Attempted to list provenance for content hash '{request.content_hash}'. Failed because {denial_reason}",
            )
        store_root = self._store_root(workflow)
        if store_root is None:
            return ListProvenanceRecordsForHashResultFailure(
                failure_reason=ProvenanceQueryFailureReason.STORE_UNAVAILABLE,
                result_details="Attempted to list provenance by content hash. Failed because the provenance store could not be located.",
            )
        records = await asyncio.to_thread(read_records_for_content_hash, store_root, request.content_hash)
        records_denial_reason = self._saved_artifacts_denial_reason(records)
        if records_denial_reason is not None:
            return ListProvenanceRecordsForHashResultFailure(
                failure_reason=ProvenanceQueryFailureReason.NOT_AUTHORIZED,
                result_details=f"Attempted to list provenance for content hash '{request.content_hash}'. Failed because {records_denial_reason}",
            )
        return ListProvenanceRecordsForHashResultSuccess(
            records=[ProvenanceRecordHeader.from_record(loaded.record) for loaded in records],
            result_details=f"Found {len(records)} provenance record(s) for the content hash.",
        )

    @handles(ListProvenancedArtifactsRequest)
    async def on_list_provenanced_artifacts_request(
        self,
        request: ListProvenancedArtifactsRequest,  # noqa: ARG002
        workflow: WorkflowRuntime | None = None,
    ) -> ListProvenancedArtifactsResultSuccess | ListProvenancedArtifactsResultFailure:
        """Inventory every artifact with provenance, sorted by artifact type then path."""
        store_root = self._store_root(workflow)
        if store_root is None:
            return ListProvenancedArtifactsResultFailure(
                failure_reason=ProvenanceQueryFailureReason.STORE_UNAVAILABLE,
                result_details="Attempted to inventory provenanced artifacts. Failed because the provenance store could not be located.",
            )
        denial_reason = self._read_denial_reason(CheckpointSubjectType.PROVENANCE_STORE, str(store_root))
        if denial_reason is not None:
            return ListProvenancedArtifactsResultFailure(
                failure_reason=ProvenanceQueryFailureReason.NOT_AUTHORIZED,
                result_details=f"Attempted to inventory provenanced artifacts in '{store_root}'. Failed because {denial_reason}",
            )
        record_folders = await asyncio.to_thread(_record_folders, store_root)
        summaries: list[ProvenancedArtifactSummary] = []
        for folder in record_folders:
            placement = self._place_record_folder(folder, store_root, workflow)
            if self._inventory_entry_denied(folder, placement):
                continue
            summaries.append(self._summarize_record_folder(folder, placement.placed, workflow))
        summaries.sort(key=lambda s: (s.artifact_kind is None, s.artifact_kind or "", s.macro_path))
        return ListProvenancedArtifactsResultSuccess(
            artifacts=summaries,
            result_details=f"Found {len(summaries)} artifact(s) with provenance.",
        )

    def _dispatch(self, request: RequestPayload, workflow: WorkflowRuntime | None) -> ResultPayload:
        """Send a project request through dispatch for `workflow`.

        The writer locates records through dispatch, so a hook on these requests moves where it
        writes; dispatching here too keeps the reader looking in the same place.
        """
        if workflow is None:
            return self.engine.handle_request(request)
        return workflow.handle_request(request)

    def _read_denial_reason(self, subject_type: CheckpointSubjectType, subject_id: str) -> str | None:
        """Why the authorization checkpoint refuses this read, or None when it may go ahead."""
        checkpoint = AuthorizationCheckpoint(
            action=CheckpointAction.READ_PROVENANCE,
            subject_type=subject_type,
            subject_id=subject_id,
            attributes={CheckpointAttribute.ID: subject_id},
        )
        denial = self.engine.event_manager.evaluate_authorization_checkpoint(checkpoint)
        if denial is None:
            return None
        return denial.reason(default=_DENIED_DEFAULT_REASON)

    def _saved_artifacts_denial_reason(self, records: list[LoadedRecord]) -> str | None:
        """Why the checkpoint refuses any of these records' saved artifacts, or None when it allows them all."""
        saved_paths = sorted({os.path.normpath(loaded.record.artifact.path_at_save) for loaded in records})
        for saved_path in saved_paths:
            denial_reason = self._read_denial_reason(CheckpointSubjectType.ARTIFACT, saved_path)
            if denial_reason is not None:
                return denial_reason
        return None

    def _resolve_artifact_path(
        self, macro_path: str | MacroPath, workflow: WorkflowRuntime | None, failure_log_level: int | None = None
    ) -> Path | None:
        """Resolve a `str | MacroPath` location to a normalized absolute path, or None when it cannot be.

        A MacroPath is a macro by type. A string is a plain path unless the macro parser finds
        variables in it, the same test `File` applies at its boundary; a macro resolves for
        `workflow`. A relative plain path is relative to the workspace. `..` segments are collapsed
        without following symlinks, the way the writer spelled the path, so a record folder can't be
        computed outside the store. `failure_log_level` overrides how loudly a macro that can't be
        resolved is logged, for a caller that expects some to miss.
        """
        resolved = self._resolve_artifact_location(macro_path, workflow, failure_log_level)
        if resolved is None:
            return None
        return Path(os.path.normpath(resolved))

    def _resolve_artifact_location(
        self, macro_path: str | MacroPath, workflow: WorkflowRuntime | None, failure_log_level: int | None
    ) -> Path | None:
        if isinstance(macro_path, MacroPath):
            return self._resolve_macro(macro_path.parsed_macro, dict(macro_path.variables), workflow, failure_log_level)
        if not macro_path:
            return None
        try:
            parsed = ParsedMacro(macro_path)
        except MacroSyntaxError:
            parsed = None
        if parsed is not None and parsed.get_variables():
            return self._resolve_macro(parsed, {}, workflow, failure_log_level)
        candidate = Path(macro_path)
        if candidate.is_absolute():
            return candidate
        return self.engine.config_manager.workspace_path / candidate

    def _resolve_macro(
        self,
        parsed: ParsedMacro,
        variables: MacroVariables,
        workflow: WorkflowRuntime | None,
        failure_log_level: int | None = None,
    ) -> Path | None:
        result = self.engine.project_manager.get_path_for_macro_in(
            workflow,
            GetPathForMacroRequest(parsed_macro=parsed, variables=variables, failure_log_level=failure_log_level),
        )
        if not isinstance(result, GetPathForMacroResultSuccess):
            return None
        return result.absolute_path

    async def _artifact_records(
        self, macro_path: str | MacroPath, workflow: WorkflowRuntime | None
    ) -> _ArtifactRecords | _ArtifactLookupFailure:
        """All readable records for the artifact a location names, newest first, once the checkpoint allows them.

        The checkpoint is asked about the file asked about before anything is read. The records belong
        to the file they were saved for, which may not be that one, so it is then asked about each
        record's saved path, and on a hash match about the hash. A path match needs this too: on a
        case-insensitive filesystem another spelling of a refused path opens the same record folder.
        """
        artifact_path = self._resolve_artifact_path(macro_path, workflow)
        if artifact_path is None:
            return _ArtifactLookupFailure(
                ProvenanceQueryFailureReason.PATH_UNRESOLVABLE, str(macro_path), "the location could not be resolved."
            )
        denial_reason = self._read_denial_reason(CheckpointSubjectType.ARTIFACT, str(artifact_path))
        if denial_reason is not None:
            return _ArtifactLookupFailure(
                ProvenanceQueryFailureReason.NOT_AUTHORIZED, str(artifact_path), denial_reason
            )
        found = await self._find_records_for_artifact(artifact_path, workflow)
        if found.live_hash is not None and found.matched_by == ProvenanceMatchOrigin.HASH and found.records:
            denial_reason = self._read_denial_reason(CheckpointSubjectType.CONTENT_HASH, found.live_hash)
        if denial_reason is None:
            denial_reason = self._saved_artifacts_denial_reason(found.records)
        if denial_reason is not None:
            return _ArtifactLookupFailure(
                ProvenanceQueryFailureReason.NOT_AUTHORIZED, str(artifact_path), denial_reason
            )
        return found

    async def _find_records_for_artifact(
        self, artifact_path: Path, workflow: WorkflowRuntime | None
    ) -> _ArtifactRecords:
        """An artifact's records by its path, falling back to its content hash on a path miss.

        The fallback finds the history of a file renamed or copied outside the engine since it was saved.
        """
        record_dir = self._record_dir_for_path(artifact_path, workflow)
        if record_dir is not None:
            records = await asyncio.to_thread(read_records_in, record_dir)
            if records:
                return _ArtifactRecords(artifact_path, records, ProvenanceMatchOrigin.PATH)
        no_records = _ArtifactRecords(artifact_path, [], ProvenanceMatchOrigin.PATH)
        store_root = self._store_root(workflow)
        if store_root is None:
            return no_records
        live_hash = await asyncio.to_thread(_hash_regular_file, artifact_path)
        if live_hash is None:
            return no_records
        hash_records = await asyncio.to_thread(read_records_for_content_hash, store_root, live_hash)
        return _ArtifactRecords(artifact_path, hash_records, ProvenanceMatchOrigin.HASH, live_hash)

    async def _is_stale(self, record: ProvenanceRecord, artifact_path: Path, live_hash: str | None) -> bool | None:
        """Whether the queried file's bytes differ from the record's; None when the file can't be read.

        Judged against the path the caller asked about, never the record's original location: on a
        hash match the original path may since hold other bytes, which says nothing about the file
        in hand. `live_hash` is that file's hash when the lookup already read it.
        """
        if live_hash is None:
            live_hash = await asyncio.to_thread(_hash_regular_file, artifact_path)
        if live_hash is None:
            return None
        return live_hash != record.artifact.content_hash

    def _record_dir_for_path(
        self, artifact_path: Path, workflow: WorkflowRuntime | None, failure_log_level: int | None = None
    ) -> Path | None:
        """The folder holding an artifact's records, or None when the project can't place it.

        Resolves the situation macro with a placeholder record id and takes the parent, so a
        project that customized the macro is read where it writes. `failure_log_level` overrides
        how loudly a macro that can't be resolved is logged.
        """
        situation = self._dispatch(
            GetSituationRequest(situation_name=BuiltInSituation.SAVE_ARTIFACT_PROVENANCE), workflow
        )
        if not isinstance(situation, GetSituationResultSuccess):
            return None
        variables = by_path_macro_variables(
            artifact_path, self.engine.config_manager.workspace_path, PLACEHOLDER_RECORD_ID
        )
        try:
            parsed = ParsedMacro(situation.situation.macro)
        except MacroSyntaxError:
            return None
        placeholder_path = self._resolve_macro(parsed, variables, workflow, failure_log_level)
        if placeholder_path is None:
            return None
        return placeholder_path.parent

    def _place_record_folder(
        self, folder: _RecordFolder, store_root: Path, workflow: WorkflowRuntime | None
    ) -> _FolderPlacement:
        """Which file the records in `folder` belong to, and every file they could belong to.

        The pointer names the file as the workflow that saved it mapped it, and `{outputs}` can be
        inside each workflow's folder, so another workflow may resolve that name to a different
        file. A folder under `by-path/` read as the default layout is the other candidate. A
        candidate counts only when the project's macro puts its records in `folder`: it is then the
        file a by-file request would read these records for, so the checkpoint is asked about it.
        Each candidate is a guess that can miss, such as a pointer naming a directory this project
        doesn't have, so a lookup that fails is logged at debug rather than as an error.
        """
        candidates: list[Path] = []
        pointer_path = self._resolve_artifact_path(folder.artifact_location, workflow, logging.DEBUG)
        if pointer_path is not None:
            candidates.append(pointer_path)
        by_path_root = store_root / BY_PATH_DIR_NAME
        if folder.record_dir.is_relative_to(by_path_root):
            mirror_relative = folder.record_dir.relative_to(by_path_root)
            mirror_path = artifact_path_for_mirror(mirror_relative, self.engine.config_manager.workspace_path)
            if mirror_path is not None:
                candidates.append(mirror_path)
        record_dir = os.path.normpath(folder.record_dir)
        for candidate in candidates:
            placed_dir = self._record_dir_for_path(candidate, workflow, logging.DEBUG)
            if placed_dir is not None and os.path.normpath(placed_dir) == record_dir:
                return _FolderPlacement(placed=candidate, candidates=candidates)
        return _FolderPlacement(placed=None, candidates=candidates)

    def _store_root(self, workflow: WorkflowRuntime | None) -> Path | None:
        return self._resolve_macro(ParsedMacro(_STORE_ROOT_MACRO), {}, workflow)

    def _inventory_entry_denied(self, folder: _RecordFolder, placement: _FolderPlacement) -> bool:
        """Whether the checkpoint refuses listing this folder's records.

        When the project places a file in the folder, the checkpoint is asked about that file. When
        it places none, such as after the project's macro changed, the entry still shows a file's
        name and records, so the checkpoint is asked about every file it could be for and about the
        folder, and a refusal of any one leaves it out.
        """
        subjects = [placement.placed]
        if placement.placed is None:
            subjects = [*placement.candidates, folder.record_dir]
        return any(
            self._read_denial_reason(CheckpointSubjectType.ARTIFACT, str(subject)) is not None for subject in subjects
        )

    def _summarize_record_folder(
        self, folder: _RecordFolder, artifact_path: Path | None, workflow: WorkflowRuntime | None
    ) -> ProvenancedArtifactSummary:
        """An inventory entry built from the pointers alone, without parsing records.

        `artifact_path` is the file the project places in this folder (`_place_record_folder`), or
        None when it places none; the entry then shows the location as the pointer wrote it.
        """
        best_path = folder.artifact_location
        file_name = Path(folder.artifact_location).name
        if artifact_path is not None:
            best_path = self._macro_path_for(artifact_path, workflow) or str(artifact_path)
            file_name = artifact_path.name
        return ProvenancedArtifactSummary(
            macro_path=best_path,
            file_name=file_name,
            artifact_kind=self.engine.artifact_manager.artifact_kind_for_path(Path(file_name)),
            record_count=len(folder.record_ids),
            latest_record_id=folder.record_ids[-1],
        )

    def _macro_path_for(self, artifact_path: Path, workflow: WorkflowRuntime | None) -> str | None:
        """The portable macro form of a path (e.g. '{outputs}/hero.png'), when it maps into the project."""
        result = self._dispatch(AttemptMapAbsolutePathToProjectRequest(absolute_path=artifact_path), workflow)
        if not isinstance(result, AttemptMapAbsolutePathToProjectResultSuccess):
            return None
        return result.mapped_path


def _select_record(records: list[LoadedRecord], record_id: str | None) -> LoadedRecord | None:
    """The record named `record_id`, or the latest (first) when it is None; None when no record has that id."""
    if record_id is None:
        return records[0]
    return next((loaded for loaded in records if loaded.record.record_id == record_id), None)


def _hash_regular_file(path: Path) -> str | None:
    """The content hash of a regular file, or None when the path isn't one or can't be read. Blocking.

    Devices and pipes are refused rather than hashed: a read of `/dev/zero` never ends. `os.path`
    answers False where `Path` raises, as for a name too long on Python 3.12.
    """
    io_path = canonicalize_for_io(path)
    if not os.path.isfile(io_path):  # noqa: PTH113
        return None
    try:
        return hash_file(io_path)
    except OSError:
        return None


def _record_folders(store_root: Path) -> list[_RecordFolder]:
    """Each folder of records the store's by-hash pointers lead to. Blocking: walks the store.

    A folder holds one file's records wherever the project's macro put it, so the pointers find it
    without knowing that macro. Only a record file named for a record id counts, and one that is no
    longer there is skipped. Records under `other-machines/` are left out: they are of files on
    another computer, which no path here reaches.
    """
    other_machines_dir = Path(os.path.normpath(store_root / OTHER_MACHINES_DIR_NAME))
    # Each folder's records, by record id, with the artifact location each record's pointer names.
    locations_by_folder: dict[Path, dict[str, str]] = {}
    for pointer in read_pointers(store_root):
        record_path = Path(os.path.normpath(store_root / pointer.record))
        if not is_valid_record_id(record_path.stem):
            continue
        if record_path.parent == other_machines_dir:
            continue
        if not os.path.isfile(canonicalize_for_io(record_path)):  # noqa: PTH113
            continue
        locations_by_folder.setdefault(record_path.parent, {})[record_path.stem] = pointer.artifact_path
    folders: list[_RecordFolder] = []
    for record_dir, locations in locations_by_folder.items():
        record_ids = sorted(locations)
        folders.append(
            _RecordFolder(record_dir=record_dir, record_ids=record_ids, artifact_location=locations[record_ids[-1]])
        )
    return folders
