# Reading Artifact Provenance

When provenance recording is on, every save of an image, video, audio or other file writes a provenance record: which node made the file, from which source files, with which settings, and, at the highest level, the whole workflow. The engine on its own records nothing; the application running it decides when records are written. Five requests let a node read the records that exist.

| Request                                   | Answers                                                         |
| ----------------------------------------- | --------------------------------------------------------------- |
| `GetProvenanceForArtifactRequest`         | What made this file? The latest record, or one you name.        |
| `ListProvenanceRecordsForArtifactRequest` | Every save of this file, newest first.                          |
| `ListProvenanceRecordsForHashRequest`     | Every record for these exact bytes, wherever the files are now. |
| `ListProvenancedArtifactsRequest`         | Which files in the project have records.                        |
| `GetProvenancePayloadRequest`             | The full saved node or workflow behind one record.              |

They live in `griptape_nodes.retained_mode.events.artifact_provenance_events`. The record format is in `griptape_nodes.retained_mode.file_metadata.provenance_record`.

## Look up a file's record

```python
from griptape_nodes.retained_mode.events.artifact_provenance_events import (
    GetProvenanceForArtifactRequest,
    GetProvenanceForArtifactResultSuccess,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

result = await GriptapeNodes.ahandle_request(GetProvenanceForArtifactRequest(macro_path="{outputs}/hero.png"))
if isinstance(result, GetProvenanceForArtifactResultSuccess):
    record = result.record
    if record.producing_node is not None:
        made_by = record.producing_node.node_type
    sources = [source.macro_path or source.path_at_use for source in record.sources]
```

- `macro_path` takes a project macro (`{outputs}/hero.png`), a `MacroPath`, an absolute path, or a path relative to the workspace.
- Pass `record_id` to get one particular save instead of the latest.
- If the file was renamed or copied outside Griptape Nodes, the lookup finds its records by the file's contents. `matched_by` is then `ProvenanceMatchOrigin.HASH` instead of `PATH`.
- `is_stale` is `True` when the file has changed since the record was written, and `None` when the file is missing.
- `record_path` is the record file the answer was read from.
- In a synchronous `process()`, call `GriptapeNodes.handle_request(...)` instead.

## The record and its payload

Every request except `GetProvenancePayloadRequest` returns records as `ProvenanceRecordHeader`: everything about the save, with `payload` reduced to a summary. The full payload can hold an entire workflow file, so fetch it only when you need it:

```python
from griptape_nodes.retained_mode.events.artifact_provenance_events import (
    GetProvenancePayloadRequest,
    GetProvenancePayloadResultSuccess,
)

if record.payload.has_serialized_workflow:
    payload_result = await GriptapeNodes.ahandle_request(
        GetProvenancePayloadRequest(macro_path="{outputs}/hero.png", record_id=record.record_id)
    )
    if isinstance(payload_result, GetProvenancePayloadResultSuccess):
        workflow_text = payload_result.payload.serialized_workflow.workflow_file_content
```

`parameters_preview` on a record is for display only. To rebuild a node, use `payload.serialized_node`.

## When a request fails

Each failure carries a `failure_reason`:

| `failure_reason`        | Meaning                                                                   |
| ----------------------- | ------------------------------------------------------------------------- |
| `PATH_UNRESOLVABLE`     | The location couldn't be turned into a path.                              |
| `INVALID_CONTENT_HASH`  | The hash isn't in the `blake2b-256:<64 hex characters>` form.             |
| `NO_PROVENANCE_RECORDS` | The file has no records, by path or by contents.                          |
| `RECORD_NOT_FOUND`      | The file has records, but none with the `record_id` you asked for.        |
| `STORE_UNAVAILABLE`     | The project doesn't say where provenance is kept.                         |
| `NOT_AUTHORIZED`        | The application running the engine doesn't allow reading this provenance. |

The two list requests for a file or a hash, and the inventory, succeed with an empty list when there are no records, including in a project that hasn't recorded any yet.

Every request passes the engine's authorization checkpoint before reading a record, with the action `CheckpointAction.READ_PROVENANCE`. The subject is the file (`CheckpointSubjectType.ARTIFACT`, its absolute path), the hash (`CONTENT_HASH`), or for the inventory the provenance folder itself (`PROVENANCE_STORE`). Records belong to the file they were saved for, so before returning them the checkpoint is also asked about each record's saved path, and for records found by the file's contents, about the hash. If any of those is refused, the whole request fails. The inventory asks about each file it lists and leaves out the ones refused. `result_details` on a `NOT_AUTHORIZED` failure says why, in words you can show the user.

## Where records are kept

Records are YAML files in the project's `griptape-nodes-provenance` folder, which is in the workspace unless the project moves it:

- `by-path/` mirrors where each file was saved, one folder per file, one record per save, named by its record id. The ids sort by time. A project can put these folders somewhere else by changing its `save_artifact_provenance` situation; every request reads them where the project puts them.
- `other-machines/` holds the records of files a library worker on another computer saved outside every project folder. No path on this computer leads to those files, so they aren't in the inventory; `ListProvenanceRecordsForHashRequest` finds them, and `artifact.machine` names the computer.
- `by-hash/` holds a small pointer file for each record, filed under the saved bytes' hash, which is how a renamed file's records are found. The inventory finds records through these pointers, so it lists them wherever the project put them. When the project's current `save_artifact_provenance` situation no longer leads from any file to a folder of records, the inventory still lists that folder, under the file name its pointer recorded. It asks the checkpoint about the file that name leads to in this project, about the file a `by-path/` folder's layout names, and about the folder itself, and leaves the folder out if any of them is refused. A request for that file reads where the current situation puts its records, so it may not find the records the inventory counted; `ListProvenanceRecordsForHashRequest` finds them by content.

Records are never edited after they're written, and you can read them with any YAML tool. Readers accept any record whose `schema_version` has the same major version as theirs; newer records are skipped.
