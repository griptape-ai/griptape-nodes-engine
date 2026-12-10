"""Tests for the artifact capture hook around WriteFileRequest.

With no hook installed, `WriteFileRequest.provenance` is ignored and saves behave as they would
without it. With a hook, its plan and capture results sequence around the write of any file an
artifact provider claims, and a save whose record can't be planned or written fails without
keeping its file.
"""

import asyncio
import logging
import threading
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from griptape_nodes.common.project_templates.provenance_settings import ProvenanceCapturePolicy
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.artifact_events import (
    RegisterArtifactProviderRequest,
    RegisterArtifactProviderResultSuccess,
)
from griptape_nodes.retained_mode.events.os_events import (
    ExistingFilePolicy,
    FileIOFailureReason,
    WriteFileRequest,
    WriteFileResultFailure,
    WriteFileResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.provenance import (
    ProducingNodeIdentity,
    ProvenanceContent,
    ProvenanceWriteDetails,
    hash_content,
)
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SidecarContent, SituationMetadata
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    ProvenanceCapturePlan,
    ProvenanceCaptureResult,
)
from griptape_nodes.retained_mode.managers.artifact_providers.image.image_artifact_provider import (
    ImageArtifactProvider,
)
from griptape_nodes.retained_mode.managers.filesystem.file_writing import FileWriteAttemptResult
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from tests.workflow_context import unsaved_workflow_open


def _provenance() -> ProvenanceContent:
    return ProvenanceContent(producing_node=ProducingNodeIdentity(name="SaveText_1", node_type="SaveText"))


@dataclass
class _Capture:
    """One `capture_artifact_save` call, with the artifact's on-disk content at that moment."""

    facts: ArtifactWriteFacts
    provenance: ProvenanceContent
    plan: ProvenanceCapturePlan
    node_values: Mapping[str, Any] | None
    content_on_disk: bytes | None


@dataclass
class _Rollback:
    """One `rollback_capture` call."""

    plan: ProvenanceCapturePlan
    facts: ArtifactWriteFacts


@dataclass
class _RecordingHook:
    """A capture hook that writes a real record file in the store, through the engine.

    Each plan names a new record id, and the record is the file `<record id>.yaml` in the store.
    Capture writes the record before it acts on `capture_error`, `raise_in_capture` or
    `cancel_in_capture`, so a failed capture leaves a record behind for rollback to remove. Set
    `plan_none` or one of the other `raise_in_*` flags to drive the remaining failure paths.
    """

    engine: Engine
    store: Path
    plan_none: bool = False
    capture_error: str | None = None
    raise_in_plan: bool = False
    raise_in_capture: bool = False
    cancel_in_capture: bool = False
    raise_in_rollback: bool = False
    plans: list[ProvenanceContent] = field(default_factory=list)
    captures: list[_Capture] = field(default_factory=list)
    rollbacks: list[_Rollback] = field(default_factory=list)
    workflows: list[WorkflowRuntime | None] = field(default_factory=list)

    async def plan_capture(
        self, provenance: ProvenanceContent, artifact_path: Path, workflow: WorkflowRuntime | None
    ) -> ProvenanceCapturePlan | None:
        self.plans.append(provenance)
        self.workflows.append(workflow)
        if self.raise_in_plan:
            msg = "plan exploded"
            raise RuntimeError(msg)
        if self.plan_none:
            return None
        assert artifact_path.is_absolute()
        return ProvenanceCapturePlan(
            capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, record_id=f"record-{len(self.plans)}"
        )

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
        *,
        node_values: Mapping[str, Any] | None = None,
    ) -> ProvenanceCaptureResult:
        content_on_disk = facts.final_file_path.read_bytes() if facts.final_file_path.exists() else None
        self.captures.append(
            _Capture(
                facts=facts, provenance=provenance, plan=plan, node_values=node_values, content_on_disk=content_on_disk
            )
        )
        record_path = self.record_path(plan)
        # The hook's own write carries no provenance, so it never reaches the hook again.
        result = await self.engine.ahandle_request(
            WriteFileRequest(file_path=str(record_path), content="record", existing_file_policy=ExistingFilePolicy.FAIL)
        )
        assert isinstance(result, WriteFileResultSuccess), result.result_details
        assert workflow is self.workflows[-1]
        if self.raise_in_capture:
            msg = "capture exploded"
            raise RuntimeError(msg)
        if self.cancel_in_capture:
            raise asyncio.CancelledError
        if self.capture_error is not None:
            return ProvenanceCaptureResult(error_message=self.capture_error)
        return ProvenanceCaptureResult(
            details=ProvenanceWriteDetails(
                record_id=plan.record_id,
                record_path=str(record_path),
                content_hash=facts.content_hash,
                capture_policy=plan.capture_policy,
            )
        )

    async def rollback_capture(
        self,
        plan: ProvenanceCapturePlan,
        facts: ArtifactWriteFacts,
        workflow: WorkflowRuntime | None,  # noqa: ARG002
    ) -> None:
        self.rollbacks.append(_Rollback(plan=plan, facts=facts))
        if self.raise_in_rollback:
            msg = "rollback exploded"
            raise RuntimeError(msg)
        await asyncio.to_thread(self.record_path(plan).unlink, missing_ok=True)

    def record_path(self, plan: ProvenanceCapturePlan) -> Path:
        return self.store / f"{plan.record_id}.yaml"

    def records(self) -> list[str]:
        """The names of the record files in the store."""
        if not self.store.exists():
            return []
        return sorted(p.name for p in self.store.iterdir())


@pytest.fixture(autouse=True)
def unsaved_workflow(engine: Engine) -> Generator[None, None, None]:
    """The default project's directories use `{workflow_dir?:/}`, which needs a workflow to resolve."""
    with unsaved_workflow_open(engine):
        yield


@pytest.fixture(autouse=True)
def image_provider(engine: Engine) -> None:
    """Only files an artifact provider claims reach the hook, so these tests save `.png` files."""
    result = engine.handle_request(RegisterArtifactProviderRequest(provider_class=ImageArtifactProvider))
    assert isinstance(result, RegisterArtifactProviderResultSuccess), result.result_details


@pytest.fixture
def hook(engine: Engine, tmp_path: Path) -> Generator[_RecordingHook, None, None]:
    """Install a recording hook for the test, and clear it after."""
    installed = _RecordingHook(engine=engine, store=tmp_path / "store")
    engine.event_manager.set_artifact_capture_hook(installed)
    yield installed
    engine.event_manager.set_artifact_capture_hook(None)


def _write(engine: Engine, file_path: Path, content: str = "new content", **kwargs: object) -> object:
    return engine.handle_request(WriteFileRequest(file_path=str(file_path), content=content, **kwargs))  # type: ignore[arg-type]


class TestNoHook:
    """With no hook installed, provenance on a request changes nothing about the save."""

    @pytest.mark.parametrize(
        ("policy", "append", "prior_exists"),
        [
            (ExistingFilePolicy.OVERWRITE, False, True),
            (ExistingFilePolicy.FAIL, False, False),
            (ExistingFilePolicy.CREATE_NEW, False, True),
            (ExistingFilePolicy.OVERWRITE, True, True),
        ],
    )
    def test_provenance_is_ignored(
        self, engine: Engine, tmp_path: Path, policy: ExistingFilePolicy, *, append: bool, prior_exists: bool
    ) -> None:
        assert engine.event_manager.artifact_capture_hook is None
        results = {}
        for name, provenance in (("plain", None), ("carried", _provenance())):
            folder = tmp_path / name
            folder.mkdir()
            if prior_exists:
                (folder / "a.png").write_text("prior\n")
            result = _write(
                engine,
                folder / "a.png",
                "line\n",
                existing_file_policy=policy,
                append=append,
                provenance=provenance,
            )
            assert isinstance(result, WriteFileResultSuccess), result.result_details  # type: ignore[attr-defined]
            results[name] = result
            assert result.provenance is None

        plain, carried = results["plain"], results["carried"]
        assert Path(carried.final_file_path).name == Path(plain.final_file_path).name
        assert Path(carried.final_file_path).read_bytes() == Path(plain.final_file_path).read_bytes()
        assert carried.bytes_written == plain.bytes_written
        assert [(d.level, d.message.replace("carried", "plain")) for d in carried.result_details.result_details] == [
            (d.level, d.message) for d in plain.result_details.result_details
        ]
        assert sorted(p.name for p in (tmp_path / "carried").iterdir()) == sorted(
            p.name for p in (tmp_path / "plain").iterdir()
        )

    def test_clearing_the_hook_stops_capture(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        engine.event_manager.set_artifact_capture_hook(None)
        result = _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert hook.plans == []

    def test_setting_a_hook_replaces_the_one_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        replacement = _RecordingHook(engine=engine, store=tmp_path / "other-store")
        engine.event_manager.set_artifact_capture_hook(replacement)
        _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert engine.event_manager.artifact_capture_hook is replacement
        assert len(replacement.plans) == 1
        assert hook.plans == []


class TestWhichWritesReachTheHook:
    def test_request_without_provenance_or_sidecar_never_reaches_the_hook(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        result = _write(engine, tmp_path / "a.png")
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.plans == []

    def test_a_file_no_provider_claims_never_reaches_the_hook(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        situation = SituationMetadata(name="save_workflow", macro="{workflows}/flow.py")
        result = _write(engine, tmp_path / "flow.py", file_metadata=SidecarContent(situation=situation))
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.plans == []

    def test_sidecar_only_request_reaches_the_hook_with_its_situation(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        situation = SituationMetadata(name="save_node_output", macro="{outputs}/a.png")
        result = _write(engine, tmp_path / "a.png", file_metadata=SidecarContent(situation=situation))
        assert isinstance(result, WriteFileResultSuccess)
        assert len(hook.plans) == 1
        assert hook.plans[0].situation == situation

    def test_provenance_without_a_situation_takes_the_sidecars(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        situation = SituationMetadata(name="save_node_output", macro="{outputs}/a.png")
        result = _write(
            engine, tmp_path / "a.png", provenance=_provenance(), file_metadata=SidecarContent(situation=situation)
        )
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.plans[0].situation == situation
        assert hook.plans[0].producing_node == _provenance().producing_node

    def test_plan_none_saves_as_without_a_hook(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        hook.plan_none = True
        result = _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert hook.captures == []
        assert (tmp_path / "a.png").read_text() == "new content"

    def test_hook_receives_the_workflow_the_write_resolves_in(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert hook.workflows == [engine.current_workflow()]


class TestCapture:
    def test_success_returns_the_details_on_the_result(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        result = _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is not None
        assert Path(result.provenance.record_path).exists()
        assert len(hook.captures) == 1
        facts = hook.captures[0].facts
        assert facts.content_hash == hash_content(b"new content")
        assert facts.size_bytes == len(b"new content")

    def test_the_record_is_written_under_the_planned_record_id(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        result = _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.captures[0].plan.record_id == "record-1"
        assert hook.records() == ["record-1.yaml"]

    def test_an_engine_save_passes_no_node_values(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        _write(engine, tmp_path / "a.png", provenance=_provenance())
        assert hook.captures[0].node_values is None

    def test_capture_names_the_collision_walked_path(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        (tmp_path / "a.png").write_text("taken")
        result = _write(
            engine, tmp_path / "a.png", existing_file_policy=ExistingFilePolicy.CREATE_NEW, provenance=_provenance()
        )
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.captures[0].facts.final_file_path == Path(result.final_file_path)
        assert Path(result.final_file_path) != tmp_path / "a.png"

    def test_situation_variables_are_rewritten_for_this_write_only(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        provenance = ProvenanceContent(
            situation=SituationMetadata(name="save_node_output", variables={"file_extension": "txt"})
        )
        _write(engine, tmp_path / "a.png", provenance=provenance)
        assert hook.captures[0].provenance is not provenance
        assert hook.captures[0].provenance.situation == provenance.situation


class TestRecordFailure:
    """No record, no file: a save whose record can't be planned or written never keeps its file."""

    @pytest.mark.parametrize("policy", list(ExistingFilePolicy))
    @pytest.mark.parametrize(
        ("failure", "reason"),
        [
            ("capture_error", "record store unavailable"),
            ("raise_in_capture", "capture exploded"),
            ("raise_in_plan", "plan exploded"),
        ],
    )
    def test_a_save_never_keeps_its_file_without_its_record(  # noqa: PLR0913
        self,
        engine: Engine,
        tmp_path: Path,
        hook: _RecordingHook,
        caplog: pytest.LogCaptureFixture,
        *,
        policy: ExistingFilePolicy,
        failure: str,
        reason: str,
    ) -> None:
        file_path = tmp_path / "hero.png"
        prior = "prior content" if policy is ExistingFilePolicy.OVERWRITE else None
        if prior is not None:
            file_path.write_text(prior)
        if failure == "capture_error":
            hook.capture_error = reason
        else:
            setattr(hook, failure, True)

        # A caller that lowers its failure results' log level still gets the write's own ERROR line.
        with caplog.at_level(logging.ERROR, logger="griptape_nodes"):
            result = _write(
                engine,
                file_path,
                existing_file_policy=policy,
                provenance=_provenance(),
                failure_log_level=logging.DEBUG,
            )

        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        message = str(result.result_details)
        assert "the file was not saved" in message
        assert reason in message
        # Nothing new is left in the folder: no file, and no collision-walked sibling.
        assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ([file_path.name] if prior else [])
        if prior is not None:
            assert file_path.read_text() == prior
        # A capture that wrote its record before failing is rolled back, by the plan's record id.
        assert hook.records() == []
        if failure == "raise_in_plan":
            assert hook.rollbacks == []
        else:
            assert len(hook.rollbacks) == 1
            assert hook.rollbacks[0].plan is hook.captures[0].plan
            assert hook.rollbacks[0].facts is hook.captures[0].facts
        # Logged at ERROR, naming the file and the reason.
        logged = [
            r.getMessage() for r in caplog.records if r.levelno == logging.ERROR and "not saved" in r.getMessage()
        ]
        assert any(str(file_path) in line and reason in line for line in logged), logged

    def test_a_record_failure_logs_its_error_line_once(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A caller that leaves `failure_log_level` alone still gets exactly one ERROR line.

        The result's own `result_details` carries the same message; if it logged at ERROR too, the
        line would appear twice for every record failure with no caller around to demote it.
        """
        hook.capture_error = "record store unavailable"
        with caplog.at_level(logging.ERROR, logger="griptape_nodes"):
            result = _write(engine, tmp_path / "hero.png", provenance=_provenance())

        assert isinstance(result, WriteFileResultFailure)
        logged = [
            r.getMessage() for r in caplog.records if r.levelno == logging.ERROR and "not saved" in r.getMessage()
        ]
        assert len(logged) == 1, logged

    @pytest.mark.parametrize("policy", [ExistingFilePolicy.FAIL, ExistingFilePolicy.CREATE_NEW])
    def test_a_failed_record_rolls_back_an_exclusive_create(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, policy: ExistingFilePolicy
    ) -> None:
        hook.capture_error = "record store unavailable"
        result = _write(engine, tmp_path / "hero.png", existing_file_policy=policy, provenance=_provenance())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "record store unavailable" in str(result.result_details)
        assert not (tmp_path / "hero.png").exists()
        # Captured after the write: the file was on disk when the hook ran.
        assert hook.captures[0].content_on_disk == b"new content"

    def test_an_overwrite_captures_first_and_a_failed_record_leaves_the_prior_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        (tmp_path / "hero.png").write_text("prior content")
        hook.capture_error = "record store unavailable"
        result = _write(engine, tmp_path / "hero.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert (tmp_path / "hero.png").read_text() == "prior content"
        assert hook.captures[0].content_on_disk == b"prior content"

    def test_failed_overwrite_rolls_back_the_record_captured_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.png"
        file_path.write_text("prior content")
        disk_full = FileWriteAttemptResult(
            bytes_written=None,
            failure_reason=FileIOFailureReason.IO_ERROR,
            error_message=f"Attempted to write to file '{file_path}'. Failed due to: disk full.",
        )
        with patch.object(type(engine.os_manager.writer), "_attempt_atomic_file_write", return_value=disk_full):
            result = _write(engine, file_path, provenance=_provenance())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert file_path.read_text() == "prior content"
        assert len(hook.rollbacks) == 1
        assert hook.rollbacks[0].plan.record_id == "record-1"
        assert hook.rollbacks[0].facts.content_hash == hash_content(b"new content")
        assert hook.records() == []

    def test_failed_rollback_still_returns_the_write_failure(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.png"
        file_path.write_text("prior content")
        hook.raise_in_rollback = True
        disk_full = FileWriteAttemptResult(
            bytes_written=None, failure_reason=FileIOFailureReason.IO_ERROR, error_message="disk full"
        )
        with patch.object(type(engine.os_manager.writer), "_attempt_atomic_file_write", return_value=disk_full):
            result = _write(engine, file_path, provenance=_provenance())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR


class TestCancellation:
    """A save cancelled around its capture keeps the store's rule: no record without its save."""

    def test_a_cancelled_capture_after_the_write_removes_the_new_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.cancel_in_capture = True
        file_path = tmp_path / "hero.png"
        request = WriteFileRequest(
            file_path=str(file_path),
            content="new content",
            existing_file_policy=ExistingFilePolicy.FAIL,
            provenance=_provenance(),
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.ahandle_request(request))
        assert not file_path.exists()
        assert len(hook.rollbacks) == 1
        assert hook.records() == []

    def test_a_cancelled_capture_before_an_overwrite_rolls_back_and_keeps_the_prior_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.cancel_in_capture = True
        file_path = tmp_path / "hero.png"
        file_path.write_text("prior content")
        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_provenance())
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.ahandle_request(request))
        assert file_path.read_text() == "prior content"
        assert len(hook.rollbacks) == 1
        assert hook.records() == []

    def test_an_overwrite_whose_write_task_ends_cancelled_rolls_back_the_record_captured_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.png"
        file_path.write_text("prior content")
        writer_type = type(engine.os_manager.writer)
        real_write_in_place = writer_type._write_in_place

        # Stands in for event-loop shutdown, the only thing that cancels the write task itself: the
        # write's outcome is then unknown, and the record captured before it is rolled back.
        async def cancel_the_artifact_write(
            writer: object, request: WriteFileRequest, path: Path, content: str | bytes
        ) -> object:
            if path == file_path:
                raise asyncio.CancelledError
            return await real_write_in_place(writer, request, path, content)  # type: ignore[arg-type]

        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_provenance())
        with (
            patch.object(writer_type, "_write_in_place", cancel_the_artifact_write),
            pytest.raises(asyncio.CancelledError),
        ):
            asyncio.run(engine.ahandle_request(request))
        assert len(hook.captures) == 1
        assert len(hook.rollbacks) == 1
        assert hook.records() == []
        assert file_path.read_text() == "prior content"

    @pytest.mark.parametrize("cancels", [1, 2])
    def test_an_overwrite_cancelled_while_its_bytes_land_keeps_its_record(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, cancels: int
    ) -> None:
        file_path = tmp_path / "hero.png"
        file_path.write_text("prior content")
        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_provenance())

        with pytest.raises(asyncio.CancelledError):
            _cancel_while_writing(engine, request, file_path, "_attempt_atomic_file_write", cancels=cancels)

        assert file_path.read_text() == "new content"
        assert len(hook.captures) == 1
        assert hook.rollbacks == []
        assert hook.captures[0].facts.final_file_path == file_path
        assert hook.records() == ["record-1.yaml"]

    @pytest.mark.parametrize("cancels", [1, 2])
    @pytest.mark.parametrize("policy", [ExistingFilePolicy.CREATE_NEW, ExistingFilePolicy.FAIL])
    def test_a_new_file_cancelled_while_its_bytes_land_is_removed(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, policy: ExistingFilePolicy, cancels: int
    ) -> None:
        file_path = tmp_path / "hero.png"
        request = WriteFileRequest(
            file_path=str(file_path), content="new content", existing_file_policy=policy, provenance=_provenance()
        )

        with pytest.raises(asyncio.CancelledError):
            _cancel_while_writing(engine, request, file_path, "_attempt_file_write", cancels=cancels)

        assert not file_path.exists()
        assert hook.captures == []


def _cancel_while_writing(
    engine: Engine, request: WriteFileRequest, file_path: Path, attempt_name: str, *, cancels: int = 1
) -> None:
    """Cancel the save `cancels` times while the write thread for `file_path` runs, then let it finish.

    `attempt_name` is the writer method that runs on the write thread for this request's policy.
    Writes to any other path (the hook's own records) run unhindered. Repeat cancels arrive a few
    loop turns apart, while the save is already handling the first.
    """
    writer_type = type(engine.os_manager.writer)
    real_attempt = getattr(writer_type, attempt_name)
    started = threading.Event()
    release = threading.Event()

    def held_attempt(writer: object, **kwargs: object) -> object:
        if kwargs["file_path_display"] == file_path:
            started.set()
            release.wait(timeout=5)
        return real_attempt(writer, **kwargs)

    async def save_then_cancel() -> None:
        task = asyncio.ensure_future(engine.ahandle_request(request))
        assert await asyncio.to_thread(started.wait, 5)
        for _ in range(cancels):
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
        release.set()
        await task

    with patch.object(writer_type, attempt_name, held_attempt):
        asyncio.run(save_then_cancel())


class TestAppend:
    def test_an_append_never_reaches_the_hook(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        file_path = tmp_path / "log.png"
        file_path.write_text("line one\n")
        result = _write(engine, file_path, "line two\n", append=True, provenance=_provenance())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert file_path.read_text() == "line one\nline two\n"
        assert hook.plans == []


class TestCapturePlan:
    def test_rejects_a_plan_that_records_nothing(self) -> None:
        with pytest.raises(ValueError, match="capture_policy"):
            ProvenanceCapturePlan(capture_policy=ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED, record_id="record-1")


class TestHookExceptions:
    def test_plan_exception_fails_the_save_before_any_bytes_move(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_plan = True
        result = _write(engine, tmp_path / "hero.png", provenance=_provenance())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "plan exploded" in str(result.result_details)
        assert "could not plan or write" in str(result.result_details)
        assert not (tmp_path / "hero.png").exists()
        assert hook.captures == []

    def test_a_plan_exception_does_not_fail_a_save_no_provider_claims(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_plan = True
        situation = SituationMetadata(name="save_workflow", macro="{workflows}/flow.py")
        result = _write(engine, tmp_path / "flow.py", file_metadata=SidecarContent(situation=situation))
        assert isinstance(result, WriteFileResultSuccess)
        assert (tmp_path / "flow.py").read_text() == "new content"

    def test_capture_exception_counts_as_a_failed_capture(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_capture = True
        result = _write(
            engine, tmp_path / "hero.png", existing_file_policy=ExistingFilePolicy.FAIL, provenance=_provenance()
        )
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "capture exploded" in str(result.result_details)
        assert not (tmp_path / "hero.png").exists()
