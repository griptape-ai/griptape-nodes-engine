"""Provenance record format: the immutable document written for each recorded save, and its store.

One record is written per recorded save event, never overwritten. Canonical records live in the
provenance store's `by-path/` mirror, except records of files a library worker on another computer
saved outside every project directory, which no path on this computer reaches: those live in
`other-machines/`. Each record write also drops a pointer file under `by-hash/` so content that
moves or is copied outside the engine can be re-associated with its history. Records are YAML with
in-band comments so a reader (human or agent) can interpret them cold; at `full_workflow_snapshot`
each record embeds the entire workflow as runnable .py file text.

The record envelope is a supported external contract: people commit these files and build tooling
against them. Readers accept any 1.x schema version; additive fields bump the minor version,
breaking changes bump the major.

An application that records provenance writes records from its `ArtifactCaptureHook`
(`retained_mode/managers/artifact_capture.py`), with the dump functions and the by-path layout
defined here so writer and reader agree on the format. The store readers here (`read_record_file`,
`read_records_in`, `latest_record_in`, `read_records_for_content_hash`, `read_pointers`) are the one
way records are read from disk: the engine's `ProvenanceQueryManager` uses them, and so can a
capture hook linking a save to its sources. The provenance a save carries (`ProvenanceContent`) and the content hash
(`hash_content`, `hash_file`) are in `file_metadata/provenance.py`.
"""

from __future__ import annotations

import io
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

import semver
from pydantic import BaseModel, Field
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.scalarstring import LiteralScalarString

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
from griptape_nodes.files.path_utils import (
    canonicalize_for_io,
    decompose_source_path,
    strip_windows_long_path_prefix,
)
from griptape_nodes.retained_mode.file_metadata.provenance import (
    CONTENT_HASH_ALGORITHM,
    CONTENT_HASH_HEX_LENGTH,
    ProducingNodeIdentity,
)
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SituationMetadata

if TYPE_CHECKING:
    from griptape_nodes.common.macro_parser import MacroVariables
    from griptape_nodes.retained_mode.managers.engine_identity_manager import EngineIdentity

logger = logging.getLogger("griptape_nodes")

RECORD_SCHEMA_VERSION = "1.0.0"

# Layout inside the provenance store. Writers resolve the by-path location through the
# SAVE_ARTIFACT_PROVENANCE situation macro; these names are the pieces readers and derived paths
# (by-hash pointers) build from.
BY_PATH_DIR_NAME = "by-path"
BY_HASH_DIR_NAME = "by-hash"
# Records of files saved on another computer outside every project directory, one
# `<record_id>.yaml` each: there is no path on this computer to mirror.
OTHER_MACHINES_DIR_NAME = "other-machines"

# Fan-out sharding for by-hash/: the first N hex chars of the digest become an intermediate
# directory so one directory never accumulates every hash.
BY_HASH_SHARD_CHARS = 2

# Format tag for the serialized-node block inside a record's payload: the engine's plain-data
# commands layout (griptape_nodes.serialization.commands) plus the encoded unique-values pool it
# keys into, the same transport the clipboard uses.
SERIALIZED_NODE_FORMAT = "gtn-commands-json-v1"

RECORD_FILE_EXTENSION = "yaml"
# The record id a reader passes to the SAVE_ARTIFACT_PROVENANCE macro: the resolved path's parent is
# the artifact's record folder.
PLACEHOLDER_RECORD_ID = "_"
_RECORD_GLOB = f"*.{RECORD_FILE_EXTENSION}"

# The by-path folder that holds records of files saved outside the workspace. Files inside the
# workspace mirror their workspace-relative path; every other file goes under this folder, then a
# segment naming where it lives. A workspace path whose first segment could be read as this name
# (`_could_read_as_outside_dir`) gains one more underscore. So when the situation macro puts
# `{drive_volume_mount?:/}` right after `by-path/`, as the default does, the two never share a folder.
OUTSIDE_WORKSPACE_DIR = "_outside_workspace"
# Kind segments under OUTSIDE_WORKSPACE_DIR. A Windows drive is its letter (`C`), a macOS volume or
# Linux mount is its decomposed mount (`Volumes/Ext`, `mnt/nas`).
_OUTSIDE_ROOT_KIND = "root"
_OUTSIDE_UNC_KIND = "unc"
# A UNC location names a server and a share before the path inside the share.
_UNC_LOCATION_SEGMENTS = 2

_RECORD_ID_RANDOM_BYTES = 4
_RECORD_ID_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%S%f"
# What _RECORD_ID_TIMESTAMP_FORMAT and _RECORD_ID_RANDOM_BYTES produce: 8 date digits, 'T', 12 time digits.
_RECORD_ID_PATTERN = re.compile(rf"[0-9]{{8}}T[0-9]{{12}}Z-[0-9a-f]{{{2 * _RECORD_ID_RANDOM_BYTES}}}")
_HEX_DIGITS = frozenset("0123456789abcdef")


class ProvenanceRelationship(StrEnum):
    """How the artifact came to exist, from the record's point of view."""

    PRODUCED = "produced"


class ArtifactIdentity(BaseModel):
    """Identity of the saved artifact: the final on-disk truth for this save event."""

    path_at_save: str = Field(
        description=(
            "Absolute path the bytes landed at (post collision-walk and extension coercion), on "
            "the computer `machine` names, or on the capturing machine when it is null. "
            "Machine-local truth as of this save; macro_path is the portable identity."
        )
    )
    machine: str | None = Field(
        default=None,
        description=(
            "Network name of the computer a library worker saved the file on, when the file is "
            "outside every project directory there. Null when path_at_save is a path on the "
            "capturing machine."
        ),
    )
    macro_path: str | None = Field(
        default=None,
        description=(
            "Portable macro form of path_at_save (e.g. '{outputs}/hero.png') when the path maps "
            "into a project directory; re-resolves against the current project on any machine. "
            "Null when the location has no macro mapping."
        ),
    )
    file_name: str
    content_hash: str = Field(description="Hash of the exact bytes written, e.g. 'blake2b-256:<hex>'")
    size_bytes: int
    extension_coerced_from: str | None = Field(
        default=None, description="Requested extension when sniff-and-swap renamed the file"
    )


class EngineHost(BaseModel):
    """An engine and the computer it runs on."""

    engine_id: str
    engine_name: str = Field(
        description=(
            "The engine's name when the record was written. When ran_on names another engine, the name "
            "that engine had when its library worker started. An engine can be renamed later."
        )
    )
    hostname: str = Field(description="Network name of the computer the engine runs on; empty when it reports none")

    @classmethod
    def from_identity(cls, identity: EngineIdentity) -> EngineHost:
        """The record's form of an engine's identity."""
        return cls(engine_id=identity.engine_id, engine_name=identity.engine_name, hostname=identity.hostname)


class WorkflowIdentity(BaseModel):
    """Workflow context at save time; a record with none means the workflow was never saved."""

    name: str | None = None
    flow_name: str | None = None
    created: str | None = None
    modified: str | None = None
    engine_version_created_with: str | None = None


class LoopPassRecord(BaseModel):
    """One pass of one loop the save ran in."""

    loop_node: str = Field(
        description="The loop node the artist placed: a loop group, or the Start node of a Start/End loop"
    )
    index: int = Field(description="The pass's position, starting at 0; not the value a For loop counts with")
    count: int | None = Field(
        default=None,
        description=(
            "How many passes the loop is set to run; a Break can end it sooner. Absent for a While loop, "
            "which doesn't know until it stops"
        ),
    )
    item: Any = Field(
        default=None,
        description=(
            "LOSSY, display-only form of the value the pass worked on: the For Each item, or the number a "
            "For loop was on. A number, true/false, short text, or short list or dict is kept as is, longer "
            "text is cut to 200 characters, a file is its full path, and anything else is a line naming its type "
            "(such as 'list (100 items)' or \"ImageArtifact 'render.png' (300 KB)\"). Absent for a While loop, "
            "and for a value that only exists in a running engine's memory. Never rehydrate from this."
        ),
    )


class SourceLink(BaseModel):
    """Lineage edge to one source artifact, hybrid form: precise reference plus summary.

    A null record_id is a chain break: the source has no discoverable record (never saved through
    the engine, a file older than provenance, or an input from another project). The path and hash
    are still recorded so the break is a fact, not a blank.
    """

    path_at_use: str = Field(description="Absolute path the source was consumed from, on the capturing machine")
    macro_path: str | None = Field(
        default=None,
        description=(
            "Portable macro form of path_at_use when it maps into a project directory; "
            "null for locations outside every project directory"
        ),
    )
    parameter_name: str | None = None
    record_id: str | None = None
    content_hash: str | None = Field(default=None, description="Hash of the source's bytes as consumed")
    matches_latest_record: bool | None = Field(
        default=None, description="False when the source changed after its latest record; null on chain break"
    )
    summary: str | None = Field(default=None, description="The source record's summary_line, copied verbatim")
    discovery_error: str | None = Field(
        default=None, description="Artist-readable cause when discovery degraded for this source"
    )


class SerializedNodePayload(BaseModel):
    """The producing node via the full serialize-node protocol: rebuildable by an engine.

    `node_commands` holds the plain-data commands layout of griptape_nodes.serialization.commands
    (a one-node SerializedSelectedNodesCommands, exactly what the clipboard writes), and
    `parameter_values` the encoded value pool of griptape_nodes.serialization.values it keys into.
    Changes to those layouts must keep old records decodable, or bump RECORD_SCHEMA_VERSION.
    """

    node_commands: dict[str, Any] = Field(
        description=(
            "The producing node as a one-node SerializedSelectedNodesCommands in the engine's "
            "plain-data commands layout (encode_commands/decode_commands): readable AND the "
            "FAITHFUL form for rehydration, the same transport the clipboard uses. Its "
            "set_parameter_value_commands key into parameter_values."
        )
    )
    parameter_values: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The unique parameter values the node commands key into, each in the engine's "
            "encoded plain-data value form (griptape_nodes.serialization.values)."
        ),
    )
    format: str = Field(description=f"Format tag for this block; currently '{SERIALIZED_NODE_FORMAT}'")


class SerializedWorkflowPayload(BaseModel):
    """The entire workflow embedded as a runnable .py workflow file's text."""

    workflow_file_content: str = Field(
        description="Full text of a runnable workflow .py file capturing the whole flow at save time",
    )
    workflow_file_hash: str = Field(description="Content hash of workflow_file_content for integrity checks")


class ProvenancePayload(BaseModel):
    """Faithful payload block: the record's engine-deserializable truth.

    Presence of a sub-object is the answer to "do you have it": records at producing_node_only
    carry serialized_node; full_workflow_snapshot adds serialized_workflow. An engine rebuilds the
    node from serialized_node with the same machinery paste and workflow load use;
    serialized_workflow's text extracts to disk as a loadable .py.
    """

    serialized_node: SerializedNodePayload | None = None
    serialized_workflow: SerializedWorkflowPayload | None = None


class _RecordEnvelopeFields(BaseModel):
    """Shared envelope fields: everything about a save event except the payload."""

    schema_version: str = RECORD_SCHEMA_VERSION
    record_id: str
    saved_at: str = Field(description="UTC ISO-8601 timestamp of the save event")
    capture_policy: ProvenanceCapturePolicy = Field(
        description="The level the record was written at; never no_provenance_recorded"
    )
    relationship: ProvenanceRelationship = ProvenanceRelationship.PRODUCED
    engine_version: str | None = None
    summary_line: str | None = Field(
        default=None, description="One-line human summary; children copy it into their parent links verbatim"
    )
    recorded_by: EngineHost | None = Field(default=None, description="The engine that wrote this record.")
    ran_on: EngineHost | None = Field(default=None, description="The engine that saved the file.")
    artifact: ArtifactIdentity
    producing_node: ProducingNodeIdentity | None = Field(
        default=None,
        description=(
            "The node that saved the file. A save from inside a loop names the node the artist "
            "placed, not the copy the loop ran for one pass. The payload and situation.variables "
            "keep the copy's name, as the save ran."
        ),
    )
    loop_passes: list[LoopPassRecord] | None = Field(
        default=None,
        description=(
            "The pass of each loop the save ran in, outermost loop first. Absent when the saving node "
            "ran in no loop of its own workflow: a node inside a Workflow node doesn't see loops "
            "around that Workflow node."
        ),
    )
    parameters_preview: dict[str, Any] | None = Field(
        default=None,
        description=(
            "LOSSY, display-only projection of the producing node's parameter values. "
            "The payload block is the only faithful representation; never rehydrate from this."
        ),
    )
    parameters_omitted: list[str] | None = Field(
        default=None, description="Names of exclude_from_metadata parameters: redaction is visible, not silent"
    )
    workflow: WorkflowIdentity | None = None
    situation: SituationMetadata | None = None
    sources: list[SourceLink] = Field(default_factory=list)


class ProvenanceRecord(_RecordEnvelopeFields):
    """The immutable per-save-event provenance document, as stored on disk.

    One self-contained file: the envelope plus the full faithful payload. This shape never goes
    over the wire wholesale, because payloads embed entire workflows and run to hundreds of KB.
    Query results carry ProvenanceRecordHeader instead.
    """

    payload: ProvenancePayload = Field(default_factory=ProvenancePayload)


class ProvenancePayloadSummary(BaseModel):
    """What a record's payload holds, without holding it.

    Enough for a caller to decide whether fetching the full payload (GetProvenancePayloadRequest)
    is worth the weight.
    """

    has_serialized_node: bool = False
    has_serialized_workflow: bool = False
    parameter_value_count: int | None = Field(
        default=None, description="Number of unique parameter values in the serialized-node payload"
    )
    workflow_file_chars: int | None = Field(default=None, description="Length of the embedded workflow .py text")
    workflow_file_hash: str | None = None

    @classmethod
    def from_payload(cls, payload: ProvenancePayload) -> ProvenancePayloadSummary:
        """Summarize a full payload for the wire."""
        summary = cls()
        if payload.serialized_node is not None:
            summary.has_serialized_node = True
            summary.parameter_value_count = len(payload.serialized_node.parameter_values)
        if payload.serialized_workflow is not None:
            summary.has_serialized_workflow = True
            summary.workflow_file_chars = len(payload.serialized_workflow.workflow_file_content)
            summary.workflow_file_hash = payload.serialized_workflow.workflow_file_hash
        return summary


class ProvenanceRecordHeader(_RecordEnvelopeFields):
    """The wire shape of a record: the full envelope, with the payload summarized.

    Same fields as the on-disk record except `payload` carries a ProvenancePayloadSummary instead
    of the (potentially huge) payload itself.
    """

    payload: ProvenancePayloadSummary = Field(default_factory=ProvenancePayloadSummary)

    @classmethod
    def from_record(cls, record: ProvenanceRecord) -> ProvenanceRecordHeader:
        """Build the wire header from an on-disk record."""
        envelope = record.model_dump(exclude={"payload"})
        return cls(**envelope, payload=ProvenancePayloadSummary.from_payload(record.payload))


class ByHashPointer(BaseModel):
    """Content of a by-hash pointer file: where the canonical record lives.

    The record path is relative to the provenance store root so the pointer survives the store
    being moved or committed to another machine. When a project's macro puts records outside the
    store, it is absolute instead. The artifact descriptor uses the portable macro form when one
    exists.
    """

    schema_version: str = RECORD_SCHEMA_VERSION
    record: str = Field(
        description=(
            "Path to the canonical record, POSIX separators: relative to the store root, or absolute "
            "when the record is outside the store"
        )
    )
    artifact_path: str = Field(
        description=(
            "The artifact this hash belonged to: macro form when mappable, otherwise the absolute path,"
            " which for a record under other-machines/ is the path on the computer that saved the file"
        )
    )


@dataclass(frozen=True)
class LoadedRecord:
    """A record read from the store, and the file it was read from."""

    record: ProvenanceRecord
    path: Path


class _ByPathFolders(NamedTuple):
    """Where the records of one file sit in the by-path mirror: the situation macro's path variables."""

    # OUTSIDE_WORKSPACE_DIR and the file's location (`drive_volume_mount`), or None for a file
    # inside the workspace.
    location: str | None
    # The folders between that location (or the workspace) and the file (`source_relative_path`),
    # or None for none.
    relative_path: str | None
    # The file's name (`source_file_name`): the folder that holds its records.
    file_name: str


def generate_record_id(now: datetime | None = None) -> str:
    """Generate a record ID: UTC microsecond timestamp + 8 hex chars of randomness.

    Lexicographic order equals chronological order (fixed-width timestamp prefix), so the latest
    record in a directory is the lexicographic max and no index is needed. The ID doubles as the
    record's filename stem.
    """
    if now is None:
        now = datetime.now(UTC)
    timestamp = now.strftime(_RECORD_ID_TIMESTAMP_FORMAT)
    random_suffix = os.urandom(_RECORD_ID_RANDOM_BYTES).hex()
    return f"{timestamp}Z-{random_suffix}"


def is_valid_record_id(record_id: str) -> bool:
    """Whether `record_id` has the form `generate_record_id` makes.

    A record id becomes a file name in the store, and one can arrive from another process,
    so a caller-supplied '../..' must never walk out of the store.
    """
    return _RECORD_ID_PATTERN.fullmatch(record_id) is not None


def hash_hex_from_content_hash(content_hash: str) -> str:
    """Extract the bare hex digest from an 'algorithm:<hex>' content-hash string.

    The digest is validated as exactly 64 lowercase hex characters, not just prefix-checked: it
    becomes path segments under by-hash/, and a caller-supplied 'blake2b-256:../../..' must never
    walk out of the store.

    Raises:
        ValueError: If the value does not carry the expected algorithm prefix, or the digest is not
            exactly 64 lowercase hex characters.
    """
    prefix = f"{CONTENT_HASH_ALGORITHM}:"
    if not content_hash.startswith(prefix):
        msg = f"Content hash '{content_hash}' does not use the expected '{prefix}' form"
        raise ValueError(msg)
    hex_digest = content_hash.removeprefix(prefix)
    if len(hex_digest) != CONTENT_HASH_HEX_LENGTH or not _HEX_DIGITS.issuperset(hex_digest):
        msg = (
            f"Content hash '{content_hash}' does not carry a valid digest: expected exactly "
            f"{CONTENT_HASH_HEX_LENGTH} lowercase hex characters after '{prefix}'"
        )
        raise ValueError(msg)
    return hex_digest


def by_hash_dir_relative_path(content_hash: str) -> str:
    """The store-root-relative POSIX path of the folder holding a content hash's pointer files.

    Layout: by-hash/<first BY_HASH_SHARD_CHARS hex>/<full hex>.

    Raises:
        ValueError: As `hash_hex_from_content_hash`.
    """
    hex_digest = hash_hex_from_content_hash(content_hash)
    return f"{BY_HASH_DIR_NAME}/{hex_digest[:BY_HASH_SHARD_CHARS]}/{hex_digest}"


def by_hash_relative_path(content_hash: str, record_id: str) -> str:
    """The store-root-relative POSIX path of one record's by-hash pointer file.

    The pointer is named for its record, so hash-side listings sort by time like the by-path side.

    Raises:
        ValueError: If the content hash is not in the expected prefixed form (as
            `hash_hex_from_content_hash`), or the record id is not one `generate_record_id` makes.
    """
    if not is_valid_record_id(record_id):
        msg = f"Record id '{record_id}' is not a provenance record id"
        raise ValueError(msg)
    return f"{by_hash_dir_relative_path(content_hash)}/{record_id}.{RECORD_FILE_EXTENSION}"


def is_reader_compatible(record_schema_version: str) -> bool:
    """Whether this reader can read a record with the given schema version.

    Readers accept any version sharing RECORD_SCHEMA_VERSION's major. A newer major must surface as
    "record from a newer release", never as a guess; a malformed version is treated as unreadable
    rather than raising on a read path fed by user-editable files.
    """
    try:
        record_version = semver.VersionInfo.parse(record_schema_version)
    except ValueError:
        return False
    return record_version.major == semver.VersionInfo.parse(RECORD_SCHEMA_VERSION).major


def _by_path_folders(artifact_path: Path, workspace_dir: Path) -> _ByPathFolders:
    """Where the records of `artifact_path` sit in the by-path mirror; `artifact_path_for_mirror` inverts it.

    A file inside the workspace mirrors its workspace-relative path, its first segment escaped when
    it could be read as OUTSIDE_WORKSPACE_DIR. Every other file goes under OUTSIDE_WORKSPACE_DIR and
    a segment naming where it lives: `unc/<server>/<share>` for a network share, the drive letter or
    mount `decompose_source_path` found, or `root` for a path on the system root. Without the
    prefix, `/outputs/x.png` and `<workspace>/outputs/x.png` (or `C:/renders/x.png` and
    `<workspace>/C/renders/x.png`) would share a record folder.

    A file directly in a mount root (`/mnt/a.png`) is filed under `root`: `decompose_source_path`
    reads its name as the mount's, which would file it as `mnt/a.png/a.png`.
    """
    try:
        inside = Path(strip_windows_long_path_prefix(artifact_path)).relative_to(
            strip_windows_long_path_prefix(workspace_dir)
        )
    except ValueError:
        inside = None
    if inside is not None and inside.parts:
        segments = list(inside.parts)
        if _could_read_as_outside_dir(segments[0]):
            segments[0] = "_" + segments[0]
        relative_path = None
        if len(segments) > 1:
            relative_path = PurePosixPath(*segments[:-1]).as_posix()
        return _ByPathFolders(None, relative_path, segments[-1])

    normalized = strip_windows_long_path_prefix(artifact_path).replace("\\", "/")
    decomposed = decompose_source_path(artifact_path, workspace_dir)
    mount = decomposed.drive_volume_mount
    relative_path = decomposed.source_relative_path
    file_name = decomposed.source_file_name
    if normalized.startswith("//") and mount is not None:
        return _ByPathFolders(f"{OUTSIDE_WORKSPACE_DIR}/{_OUTSIDE_UNC_KIND}/{mount}", relative_path, file_name)
    if mount is not None and normalized.rstrip("/") == f"/{mount}":
        root_folders = str(PurePosixPath(mount).parent)
        return _ByPathFolders(f"{OUTSIDE_WORKSPACE_DIR}/{_OUTSIDE_ROOT_KIND}", root_folders, file_name)
    return _ByPathFolders(f"{OUTSIDE_WORKSPACE_DIR}/{mount or _OUTSIDE_ROOT_KIND}", relative_path, file_name)


def by_path_macro_variables(artifact_path: Path, workspace_dir: Path, record_id: str) -> MacroVariables:
    """The SAVE_ARTIFACT_PROVENANCE macro variables that place `artifact_path`'s record `record_id`.

    The writer passes the new record's id; a reader passes `PLACEHOLDER_RECORD_ID` and takes the
    resolved path's parent. Both build the variables here, so records are read where they are written.
    """
    folders = _by_path_folders(artifact_path, workspace_dir)
    variables: MacroVariables = {"source_file_name": folders.file_name, "provenance_record_id": record_id}
    if folders.location is not None:
        variables["drive_volume_mount"] = folders.location
    if folders.relative_path is not None:
        variables["source_relative_path"] = folders.relative_path
    return variables


def artifact_path_for_mirror(mirror_relative: Path, workspace_dir: Path) -> Path | None:
    """The artifact path one by-path folder stands for; the inverse of `_by_path_folders`.

    `mirror_relative` is the folder holding a file's records, relative to `by-path/`. A folder under
    OUTSIDE_WORKSPACE_DIR rebuilds the absolute path its location segment names; any other is
    workspace-relative, with an escaped first segment unescaped. None when a folder under
    OUTSIDE_WORKSPACE_DIR names no location.
    """
    parts = mirror_relative.parts
    if parts and parts[0] == OUTSIDE_WORKSPACE_DIR:
        return _path_for_outside_location(parts[1:])
    if parts and _is_escaped_workspace_segment(parts[0]):
        return workspace_dir / parts[0][1:] / Path(*parts[1:])
    return workspace_dir / mirror_relative


# In-band guidance for a reader (human or agent) opening a record cold. Static per schema version;
# injected as YAML comments on every record.
_RECORD_HEADER_COMMENT = f"""Griptape Nodes artifact provenance record (schema {RECORD_SCHEMA_VERSION}).
One immutable record per save event; never edited or overwritten.
The 'payload' block is the ONLY faithful representation of node/workflow state.
Everything else is identity, lineage, and display-level context."""

_RECORD_KEY_COMMENTS: dict[str, str] = {
    "recorded_by": "The engine that wrote this record, and the computer it runs on.",
    "ran_on": "The engine that saved the file, and the computer it runs on.",
    "artifact": "The saved file's identity: final on-disk truth for this save event.",
    "producing_node": "Which node performed the save; identity_source says attested vs inferred.",
    "loop_passes": (
        "The loop passes that made this file, outermost first. index starts at 0.\n"
        "item is a short preview of the pass's value. While loops have no count or item."
    ),
    "parameters_preview": (
        "Short previews of the node's values, for reading only; payload holds the real ones.\n"
        "Hidden parameters are listed in parameters_omitted."
    ),
    "workflow": "Workflow context at save time; absent means the workflow was never saved.",
    "sources": (
        "Lineage: one entry per artifact this save was made from. record_id null =\n"
        "chain break (the source has no record). content_hash is the source AS CONSUMED."
    ),
    "payload": "Engine-deserializable truth; each field explains itself below.",
}

# Per-section guidance inside the payload block, placed beside the sub-object it explains (the
# block can be hundreds of KB long).
_PAYLOAD_KEY_COMMENTS: dict[str, str] = {
    "serialized_node": (
        "The producing node, rebuildable by an engine. node_commands holds the engine's\n"
        "plain-data commands layout (readable AND faithful); its set-value commands key\n"
        "into parameter_values, the encoded unique-values pool -- the same transport the\n"
        "clipboard path uses."
    ),
    "serialized_workflow": (
        "The ENTIRE workflow as a runnable .py workflow file's text.\n"
        "Extract workflow_file_content to disk and any Griptape Nodes engine loads it."
    ),
}

_POINTER_HEADER_COMMENT = """Griptape Nodes provenance by-hash pointer.
Maps this content hash to its canonical record under by-path/ or other-machines/.
'record' is relative to the provenance store root, or absolute when the record is outside it."""


def dump_record_yaml(record: ProvenanceRecord) -> str:
    """Serialize a record to commented YAML: the on-disk record format."""
    plain = record.model_dump(mode="json", exclude_none=True)

    payload = plain.get("payload")
    if payload is not None:
        serialized_workflow = payload.get("serialized_workflow")
        if serialized_workflow is not None and serialized_workflow.get("workflow_file_content") is not None:
            # Literal block scalar: the embedded workflow .py stays readable line by line instead
            # of becoming one escape-laden quoted string.
            serialized_workflow["workflow_file_content"] = LiteralScalarString(
                serialized_workflow["workflow_file_content"]
            )
        # Guidance sits beside the field it explains: a payload block can be hundreds of KB, so a
        # comment at its top would be a scroll away.
        payload_map = CommentedMap(payload)
        for key, comment in _PAYLOAD_KEY_COMMENTS.items():
            if key in payload_map:
                payload_map.yaml_set_comment_before_after_key(key, before=comment)
        plain["payload"] = payload_map

    data = CommentedMap(plain)
    for key, comment in _RECORD_KEY_COMMENTS.items():
        if key in data:
            data.yaml_set_comment_before_after_key(key, before="\n" + comment)
    return _dump_commented(data, _RECORD_HEADER_COMMENT)


def load_record_yaml(text: str) -> ProvenanceRecord:
    """Parse a record from its on-disk YAML form.

    Raises:
        ValueError: If the text is not valid YAML or not a valid record.
    """
    return ProvenanceRecord.model_validate(_load_yaml(text))


def dump_pointer_yaml(pointer: ByHashPointer) -> str:
    """Serialize a by-hash pointer to commented YAML."""
    data = CommentedMap(pointer.model_dump(mode="json", exclude_none=True))
    return _dump_commented(data, _POINTER_HEADER_COMMENT)


def load_pointer_yaml(text: str) -> ByHashPointer:
    """Parse a by-hash pointer from its on-disk YAML form.

    Raises:
        ValueError: If the text is not valid YAML or not a valid pointer.
    """
    return ByHashPointer.model_validate(_load_yaml(text))


def read_record_file(record_file: Path) -> LoadedRecord | None:
    """Read one record file, or None (logged) when it can't be used. Blocking: reads the file.

    None when the file is missing, isn't a regular file, isn't a valid record, or was written by a
    newer major schema version. Anything but a regular file is refused before reading: a pipe or
    `/dev/zero` would never finish. The checks use `os.path`, which answers False where `Path`
    raises (a name too long for the filesystem on Python 3.12). The OS is handed the long-path form,
    as the writer's is, and the returned path is the one asked about.
    """
    io_file = canonicalize_for_io(record_file)
    if not os.path.exists(io_file):  # noqa: PTH110
        logger.debug("Provenance: skipping record '%s': it does not exist", record_file)
        return None
    if not os.path.isfile(io_file):  # noqa: PTH113
        logger.warning("Provenance: skipping record '%s': it is not a regular file", record_file)
        return None
    try:
        record = load_record_yaml(io_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning("Provenance: skipping unreadable record '%s': %s", record_file, e)
        return None
    if not is_reader_compatible(record.schema_version):
        logger.warning(
            "Provenance: record '%s' has schema version %s, written by a newer release; skipping",
            record_file,
            record.schema_version,
        )
        return None
    return LoadedRecord(record=record, path=record_file)


def read_records_in(record_dir: Path) -> list[LoadedRecord]:
    """Every usable record in an artifact's record folder, newest first. Blocking: reads the store."""
    loaded = (read_record_file(record_file) for record_file in _record_files_newest_first(record_dir))
    return [record for record in loaded if record is not None]


def latest_record_in(record_dir: Path) -> LoadedRecord | None:
    """The newest usable record in an artifact's record folder, or None. Blocking: reads the store.

    Unusable newer files are skipped, and reading stops at the first usable one.
    """
    for record_file in _record_files_newest_first(record_dir):
        loaded = read_record_file(record_file)
        if loaded is not None:
            return loaded
    return None


def read_records_for_content_hash(store_root: Path, content_hash: str) -> list[LoadedRecord]:
    """Every usable record the content hash's by-hash pointers lead to, newest first. Blocking.

    A pointer's record path is relative to the store root, or absolute when the record is outside
    it. A pointer or target that can't be used is skipped and logged.

    Raises:
        ValueError: If `content_hash` isn't a well-formed content hash.
    """
    pointer_dir = store_root / by_hash_dir_relative_path(content_hash)
    records: list[LoadedRecord] = []
    for pointer_file in _record_files_newest_first(pointer_dir):
        pointer = _read_pointer_file(pointer_file)
        if pointer is None:
            continue
        loaded = read_record_file(store_root / pointer.record)
        if loaded is not None:
            records.append(loaded)
    return records


def read_pointers(store_root: Path) -> list[ByHashPointer]:
    """Every usable by-hash pointer in the store, in no particular order. Blocking: walks the store.

    The writer leaves one pointer per record under `by-hash/`, wherever the project's macro put the
    record, so the pointers list every record without knowing that macro. Only files named for a
    record id count, and a pointer that can't be used is skipped and logged. The folder is walked
    through its long-path form.
    """
    by_hash_root = store_root / BY_HASH_DIR_NAME
    io_root = canonicalize_for_io(by_hash_root)
    if not os.path.isdir(io_root):  # noqa: PTH112
        return []
    pointers: list[ByHashPointer] = []
    for io_pointer_file in io_root.glob(f"*/*/{_RECORD_GLOB}"):
        if not is_valid_record_id(io_pointer_file.stem):
            continue
        pointer = _read_pointer_file(by_hash_root / io_pointer_file.relative_to(io_root))
        if pointer is not None:
            pointers.append(pointer)
    return pointers


def _read_pointer_file(pointer_file: Path) -> ByHashPointer | None:
    """Read one by-hash pointer, or None (logged) when it isn't a regular file or isn't a pointer."""
    io_pointer_file = canonicalize_for_io(pointer_file)
    if not os.path.isfile(io_pointer_file):  # noqa: PTH113
        logger.warning("Provenance: skipping by-hash pointer '%s': it is not a regular file", pointer_file)
        return None
    try:
        return load_pointer_yaml(io_pointer_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.debug("Provenance: skipping unreadable by-hash pointer '%s': %s", pointer_file, e)
        return None


def _record_files_newest_first(directory: Path) -> list[Path]:
    """The files in a store folder named for a record id, newest first: record ids sort by time.

    Other YAML files (a hand-kept backup, a macOS `._` file) would sort above every id, so they are
    left out. A folder `os.path` can't check, such as one with a name too long, has none. The folder
    is listed through its long-path form, and the files are named under `directory` as given.
    """
    io_directory = canonicalize_for_io(directory)
    if not os.path.isdir(io_directory):  # noqa: PTH112
        return []
    names = [path.name for path in io_directory.glob(_RECORD_GLOB) if is_valid_record_id(path.stem)]
    return [directory / name for name in sorted(names, reverse=True)]


def _load_yaml(text: str) -> Any:
    # Deeply nested brackets exhaust the parser's recursion; that file is unreadable, not a crash.
    try:
        events = list(YAML(typ="safe").parse(text))
    except (YAMLError, RecursionError) as e:
        msg = f"Not valid YAML: {e}"
        raise ValueError(msg) from e
    # The writers never emit an alias, and nested aliases expand exponentially once a record is dumped.
    if any(isinstance(event, AliasEvent) for event in events):
        msg = "Not a provenance file: it uses YAML aliases, which provenance files never contain."
        raise ValueError(msg)
    try:
        return YAML(typ="safe").load(text)
    except (YAMLError, RecursionError) as e:
        msg = f"Not valid YAML: {e}"
        raise ValueError(msg) from e


def _build_yaml() -> YAML:
    """YAML dumper with the provenance-store conventions.

    Every plain string is double-quoted so YAML 1.1 coercions (the Norway problem) can never bite;
    wide lines, block style. Literal block scalars (the embedded workflow file) keep their own
    representer.
    """
    yaml = YAML()
    yaml.default_flow_style = False
    yaml.width = 4096
    yaml.representer.add_representer(str, lambda r, d: r.represent_scalar("tag:yaml.org,2002:str", d, style='"'))
    return yaml


def _dump_commented(data: CommentedMap, header_comment: str) -> str:
    data.yaml_set_start_comment(header_comment)
    stream = io.StringIO()
    _build_yaml().dump(data, stream)
    return stream.getvalue()


def _could_read_as_outside_dir(segment: str) -> bool:
    """Whether a workspace path's first segment is OUTSIDE_WORKSPACE_DIR, or it with more leading underscores.

    Letter case is ignored: on a case-insensitive filesystem (macOS and Windows by default)
    `_Outside_Workspace` and `_outside_workspace` are the same folder.
    """
    return segment.startswith("_") and segment.lstrip("_").casefold() == OUTSIDE_WORKSPACE_DIR.lstrip("_").casefold()


def _is_escaped_workspace_segment(segment: str) -> bool:
    """Whether a mirror's first segment is a workspace segment `_by_path_folders` escaped with one more underscore."""
    return _could_read_as_outside_dir(segment) and segment != OUTSIDE_WORKSPACE_DIR


def _path_for_outside_location(parts: tuple[str, ...]) -> Path | None:
    """The absolute path a by-path folder under OUTSIDE_WORKSPACE_DIR stands for, from the parts after it."""
    if not parts:
        return None
    kind, rest = parts[0], parts[1:]
    if kind == _OUTSIDE_UNC_KIND:
        if len(rest) < _UNC_LOCATION_SEGMENTS:
            return None
        return Path("//" + "/".join(rest))
    if kind == _OUTSIDE_ROOT_KIND:
        return Path("/", *rest)
    if len(kind) == 1 and kind.isalpha():
        return Path(f"{kind}:/", *rest)
    # A macOS volume or Linux mount: its segments are the absolute path's own.
    return Path("/", *parts)
