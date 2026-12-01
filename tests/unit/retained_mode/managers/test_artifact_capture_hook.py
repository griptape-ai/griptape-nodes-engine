"""Tests for the artifact capture hook around WriteFileRequest.

With no hook installed, `WriteFileRequest.provenance` is ignored and saves behave as they would
without it. With a hook, its plan and capture results sequence around the write and its failure
policy decides whether a failed capture fails the save.
"""

import asyncio
import threading
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest

from griptape_nodes.common.project_templates.provenance_settings import (
    ProvenanceCapturePolicy,
    ProvenanceFailurePolicy,
)
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.base_events import ResultDetails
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
)
from griptape_nodes.retained_mode.file_metadata.sidecar_metadata import SidecarContent, SituationMetadata
from griptape_nodes.retained_mode.managers.artifact_capture import (
    ArtifactWriteFacts,
    ProvenanceCapturePlan,
    ProvenanceCaptureResult,
)
from griptape_nodes.retained_mode.managers.filesystem.file_writing import FileWriteAttemptResult
from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime
from tests.workflow_context import unsaved_workflow_open


def _election(failure_policy: ProvenanceFailurePolicy | None = None) -> ProvenanceContent:
    return ProvenanceContent(
        failure_policy=failure_policy,
        producing_node=ProducingNodeIdentity(name="SaveText_1", node_type="SaveText"),
    )


@dataclass
class _Capture:
    """One `capture_artifact_save` call, with the artifact's on-disk content at that moment."""

    facts: ArtifactWriteFacts
    provenance: ProvenanceContent
    content_on_disk: bytes | None


@dataclass
class _RecordingHook:
    """A capture hook that writes a real record file beside the store, through the engine.

    `failure_policy` is what its plan resolves to. Set `plan_none`, `capture_error` or one of the
    `raise_in_*` flags to drive the failure paths.
    """

    engine: Engine
    store: Path
    failure_policy: ProvenanceFailurePolicy = ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE
    plan_none: bool = False
    capture_error: str | None = None
    raise_in_plan: bool = False
    raise_in_capture: bool = False
    cancel_in_capture: bool = False
    raise_in_rollback: bool = False
    plans: list[ProvenanceContent] = field(default_factory=list)
    captures: list[_Capture] = field(default_factory=list)
    rollbacks: list[ProvenanceWriteDetails] = field(default_factory=list)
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
            capture_policy=ProvenanceCapturePolicy.PRODUCING_NODE_ONLY, failure_policy=self.failure_policy
        )

    async def capture_artifact_save(
        self,
        facts: ArtifactWriteFacts,
        provenance: ProvenanceContent,
        plan: ProvenanceCapturePlan,
        workflow: WorkflowRuntime | None,
    ) -> ProvenanceCaptureResult:
        content_on_disk = facts.final_file_path.read_bytes() if facts.final_file_path.exists() else None
        self.captures.append(_Capture(facts=facts, provenance=provenance, content_on_disk=content_on_disk))
        if self.raise_in_capture:
            msg = "capture exploded"
            raise RuntimeError(msg)
        if self.cancel_in_capture:
            raise asyncio.CancelledError
        if self.capture_error is not None:
            return ProvenanceCaptureResult(error_message=self.capture_error)
        record_path = self.store / f"{facts.final_file_path.name}.{len(self.captures)}.yaml"
        # The hook's own write carries no election, so it never reaches the hook again.
        result = await self.engine.ahandle_request(
            WriteFileRequest(file_path=str(record_path), content="record", existing_file_policy=ExistingFilePolicy.FAIL)
        )
        assert isinstance(result, WriteFileResultSuccess), result.result_details
        assert workflow is self.workflows[-1]
        return ProvenanceCaptureResult(
            details=ProvenanceWriteDetails(
                record_id=str(len(self.captures)),
                record_path=str(record_path),
                content_hash=f"len:{len(facts.final_content_bytes)}",
                capture_policy=plan.capture_policy,
            )
        )

    async def rollback_capture(self, details: ProvenanceWriteDetails, workflow: WorkflowRuntime | None) -> None:  # noqa: ARG002
        self.rollbacks.append(details)
        if self.raise_in_rollback:
            msg = "rollback exploded"
            raise RuntimeError(msg)
        await asyncio.to_thread(Path(details.record_path).unlink)


@pytest.fixture(autouse=True)
def unsaved_workflow(engine: Engine) -> Generator[None, None, None]:
    """The default project's directories use `{workflow_dir?:/}`, which needs a workflow to resolve."""
    with unsaved_workflow_open(engine):
        yield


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
    """With no hook installed, an election changes nothing about the save."""

    @pytest.mark.parametrize(
        ("policy", "append", "prior_exists"),
        [
            (ExistingFilePolicy.OVERWRITE, False, True),
            (ExistingFilePolicy.FAIL, False, False),
            (ExistingFilePolicy.CREATE_NEW, False, True),
            (ExistingFilePolicy.OVERWRITE, True, True),
        ],
    )
    def test_election_is_ignored(
        self, engine: Engine, tmp_path: Path, policy: ExistingFilePolicy, *, append: bool, prior_exists: bool
    ) -> None:
        assert engine.event_manager.artifact_capture_hook is None
        results = {}
        for name, provenance in (("plain", None), ("elected", _election(ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE))):
            folder = tmp_path / name
            folder.mkdir()
            if prior_exists:
                (folder / "a.txt").write_text("prior\n")
            result = _write(
                engine,
                folder / "a.txt",
                "line\n",
                existing_file_policy=policy,
                append=append,
                provenance=provenance,
            )
            assert isinstance(result, WriteFileResultSuccess), result.result_details  # type: ignore[attr-defined]
            results[name] = result
            assert result.provenance is None

        plain, elected = results["plain"], results["elected"]
        assert Path(elected.final_file_path).name == Path(plain.final_file_path).name
        assert Path(elected.final_file_path).read_bytes() == Path(plain.final_file_path).read_bytes()
        assert elected.bytes_written == plain.bytes_written
        assert [(d.level, d.message.replace("elected", "plain")) for d in elected.result_details.result_details] == [
            (d.level, d.message) for d in plain.result_details.result_details
        ]
        assert sorted(p.name for p in (tmp_path / "elected").iterdir()) == sorted(
            p.name for p in (tmp_path / "plain").iterdir()
        )

    def test_clearing_the_hook_stops_capture(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        engine.event_manager.set_artifact_capture_hook(None)
        result = _write(engine, tmp_path / "a.txt", provenance=_election())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert hook.plans == []

    def test_setting_a_hook_replaces_the_one_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        replacement = _RecordingHook(engine=engine, store=tmp_path / "other-store")
        engine.event_manager.set_artifact_capture_hook(replacement)
        _write(engine, tmp_path / "a.txt", provenance=_election())
        assert engine.event_manager.artifact_capture_hook is replacement
        assert len(replacement.plans) == 1
        assert hook.plans == []


class TestElection:
    def test_request_without_election_never_reaches_the_hook(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        result = _write(engine, tmp_path / "a.txt")
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.plans == []

    def test_sidecar_only_request_inherits_the_project_policies(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        situation = SituationMetadata(name="save_node_output", macro="{outputs}/a.txt")
        result = _write(engine, tmp_path / "a.txt", file_metadata=SidecarContent(situation=situation))
        assert isinstance(result, WriteFileResultSuccess)
        assert len(hook.plans) == 1
        assert hook.plans[0].failure_policy is None
        assert hook.plans[0].capture_policy is None
        assert hook.plans[0].situation == situation

    def test_an_election_without_a_situation_takes_the_sidecars(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        situation = SituationMetadata(name="save_node_output", macro="{outputs}/a.txt")
        result = _write(
            engine, tmp_path / "a.txt", provenance=_election(), file_metadata=SidecarContent(situation=situation)
        )
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.plans[0].situation == situation
        assert hook.plans[0].producing_node == _election().producing_node

    def test_plan_none_saves_as_without_a_hook(self, engine: Engine, tmp_path: Path, hook: _RecordingHook) -> None:
        hook.plan_none = True
        result = _write(engine, tmp_path / "a.txt", provenance=_election())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert hook.captures == []
        assert (tmp_path / "a.txt").read_text() == "new content"

    def test_hook_receives_the_workflow_the_write_resolves_in(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        _write(engine, tmp_path / "a.txt", provenance=_election())
        assert hook.workflows == [engine.current_workflow()]


class TestCapture:
    def test_success_returns_the_details_on_the_result(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        result = _write(engine, tmp_path / "a.txt", provenance=_election())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is not None
        assert Path(result.provenance.record_path).exists()
        assert len(hook.captures) == 1
        assert hook.captures[0].facts.final_content_bytes == b"new content"

    def test_capture_names_the_collision_walked_path(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        (tmp_path / "a.txt").write_text("taken")
        result = _write(
            engine, tmp_path / "a.txt", existing_file_policy=ExistingFilePolicy.CREATE_NEW, provenance=_election()
        )
        assert isinstance(result, WriteFileResultSuccess)
        assert hook.captures[0].facts.final_file_path == Path(result.final_file_path)
        assert Path(result.final_file_path) != tmp_path / "a.txt"

    def test_situation_variables_are_rewritten_for_this_write_only(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        election = ProvenanceContent(
            situation=SituationMetadata(name="save_node_output", variables={"file_extension": "txt"})
        )
        _write(engine, tmp_path / "a.txt", provenance=election)
        assert hook.captures[0].provenance is not election
        assert hook.captures[0].provenance.situation == election.situation


class TestFailurePolicies:
    @pytest.mark.parametrize("policy", [ExistingFilePolicy.FAIL, ExistingFilePolicy.CREATE_NEW])
    def test_fail_policy_rolls_back_an_exclusive_create(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, policy: ExistingFilePolicy
    ) -> None:
        hook.capture_error = "record store unavailable"
        result = _write(engine, tmp_path / "hero.txt", existing_file_policy=policy, provenance=_election())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "record store unavailable" in str(result.result_details)
        assert not (tmp_path / "hero.txt").exists()
        # Captured after the write: the file was on disk when the hook ran.
        assert hook.captures[0].content_on_disk == b"new content"

    def test_fail_policy_on_overwrite_captures_first_and_leaves_the_prior_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        (tmp_path / "hero.txt").write_text("prior content")
        hook.capture_error = "record store unavailable"
        result = _write(engine, tmp_path / "hero.txt", provenance=_election())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert (tmp_path / "hero.txt").read_text() == "prior content"
        assert hook.captures[0].content_on_disk == b"prior content"

    def test_failed_overwrite_rolls_back_the_record_captured_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.txt"
        file_path.write_text("prior content")
        disk_full = FileWriteAttemptResult(
            bytes_written=None,
            failure_reason=FileIOFailureReason.IO_ERROR,
            error_message=f"Attempted to write to file '{file_path}'. Failed due to: disk full.",
        )
        with patch.object(type(engine.os_manager.writer), "_attempt_atomic_file_write", return_value=disk_full):
            result = _write(engine, file_path, provenance=_election())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR
        assert file_path.read_text() == "prior content"
        assert len(hook.rollbacks) == 1
        assert not Path(hook.rollbacks[0].record_path).exists()

    def test_failed_rollback_still_returns_the_write_failure(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.txt"
        file_path.write_text("prior content")
        hook.raise_in_rollback = True
        disk_full = FileWriteAttemptResult(
            bytes_written=None, failure_reason=FileIOFailureReason.IO_ERROR, error_message="disk full"
        )
        with patch.object(type(engine.os_manager.writer), "_attempt_atomic_file_write", return_value=disk_full):
            result = _write(engine, file_path, provenance=_election())
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.IO_ERROR

    @pytest.mark.parametrize("policy", [ExistingFilePolicy.OVERWRITE, ExistingFilePolicy.FAIL])
    def test_warn_policy_keeps_the_save(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, policy: ExistingFilePolicy
    ) -> None:
        hook.failure_policy = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        hook.capture_error = "record store unavailable"
        result = _write(engine, tmp_path / "hero.txt", existing_file_policy=policy, provenance=_election())
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert (tmp_path / "hero.txt").read_text() == "new content"
        assert isinstance(result.result_details, ResultDetails)
        detail = result.result_details.result_details[0]
        assert "Provenance record failed: record store unavailable" in detail.message

    def test_warn_policy_on_overwrite_captures_after_the_write(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        (tmp_path / "hero.txt").write_text("prior content")
        hook.failure_policy = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        _write(engine, tmp_path / "hero.txt", provenance=_election())
        assert len(hook.captures) == 1
        assert hook.captures[0].content_on_disk == b"new content"


class TestCancellation:
    """A save cancelled around its capture keeps the store's rule: no record without its save."""

    def test_a_cancelled_capture_after_the_write_removes_the_new_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.cancel_in_capture = True
        file_path = tmp_path / "hero.txt"
        request = WriteFileRequest(
            file_path=str(file_path),
            content="new content",
            existing_file_policy=ExistingFilePolicy.FAIL,
            provenance=_election(),
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.ahandle_request(request))
        assert not file_path.exists()

    def test_a_cancelled_capture_under_warn_and_continue_keeps_the_file(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.cancel_in_capture = True
        hook.failure_policy = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        file_path = tmp_path / "hero.txt"
        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_election())
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.ahandle_request(request))
        assert file_path.read_text() == "new content"

    def test_an_overwrite_whose_write_task_ends_cancelled_rolls_back_the_record_captured_before_it(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        file_path = tmp_path / "hero.txt"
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

        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_election())
        with (
            patch.object(writer_type, "_write_in_place", cancel_the_artifact_write),
            pytest.raises(asyncio.CancelledError),
        ):
            asyncio.run(engine.ahandle_request(request))
        assert len(hook.captures) == 1
        assert len(hook.rollbacks) == 1
        assert not Path(hook.rollbacks[0].record_path).exists()
        assert file_path.read_text() == "prior content"

    @pytest.mark.parametrize("cancels", [1, 2])
    def test_an_overwrite_cancelled_while_its_bytes_land_keeps_its_record(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, cancels: int
    ) -> None:
        file_path = tmp_path / "hero.txt"
        file_path.write_text("prior content")
        request = WriteFileRequest(file_path=str(file_path), content="new content", provenance=_election())

        with pytest.raises(asyncio.CancelledError):
            _cancel_while_writing(engine, request, file_path, "_attempt_atomic_file_write", cancels=cancels)

        assert file_path.read_text() == "new content"
        assert len(hook.captures) == 1
        assert hook.rollbacks == []
        assert hook.captures[0].facts.final_file_path == file_path
        assert any(hook.store.iterdir())

    @pytest.mark.parametrize("cancels", [1, 2])
    @pytest.mark.parametrize("policy", [ExistingFilePolicy.CREATE_NEW, ExistingFilePolicy.FAIL])
    def test_a_new_file_cancelled_while_its_bytes_land_is_removed(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, policy: ExistingFilePolicy, cancels: int
    ) -> None:
        file_path = tmp_path / "hero.txt"
        request = WriteFileRequest(
            file_path=str(file_path), content="new content", existing_file_policy=policy, provenance=_election()
        )

        with pytest.raises(asyncio.CancelledError):
            _cancel_while_writing(engine, request, file_path, "_attempt_file_write", cancels=cancels)

        assert not file_path.exists()
        assert hook.captures == []

    def test_a_new_file_cancelled_while_its_bytes_land_is_kept_under_warn_and_continue(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.failure_policy = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        file_path = tmp_path / "hero.txt"
        request = WriteFileRequest(
            file_path=str(file_path),
            content="new content",
            existing_file_policy=ExistingFilePolicy.CREATE_NEW,
            provenance=_election(),
        )

        with pytest.raises(asyncio.CancelledError):
            _cancel_while_writing(engine, request, file_path, "_attempt_file_write")

        assert file_path.read_text() == "new content"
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
    @pytest.mark.parametrize("failure_policy", list(ProvenanceFailurePolicy))
    def test_an_append_never_reaches_the_hook(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook, failure_policy: ProvenanceFailurePolicy
    ) -> None:
        file_path = tmp_path / "log.txt"
        file_path.write_text("line one\n")
        result = _write(engine, file_path, "line two\n", append=True, provenance=_election(failure_policy))
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert file_path.read_text() == "line one\nline two\n"
        assert hook.plans == []


class TestCapturePlan:
    @pytest.mark.parametrize(
        "capture_policy",
        [ProvenanceCapturePolicy.INHERIT_PROJECT_POLICY, ProvenanceCapturePolicy.NO_PROVENANCE_RECORDED],
    )
    def test_rejects_a_capture_policy_a_resolved_plan_never_holds(
        self, capture_policy: ProvenanceCapturePolicy
    ) -> None:
        with pytest.raises(ValueError, match="capture_policy"):
            ProvenanceCapturePlan(
                capture_policy=capture_policy, failure_policy=ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE
            )

    def test_rejects_an_inherited_failure_policy(self) -> None:
        with pytest.raises(ValueError, match="failure_policy"):
            ProvenanceCapturePlan(
                capture_policy=ProvenanceCapturePolicy.FULL_WORKFLOW_SNAPSHOT,
                failure_policy=ProvenanceFailurePolicy.INHERIT_PROJECT_POLICY,
            )


class TestHookExceptions:
    def test_plan_exception_fails_a_save_that_elected_fail_artifact_save(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_plan = True
        result = _write(engine, tmp_path / "hero.txt", provenance=_election(ProvenanceFailurePolicy.FAIL_ARTIFACT_SAVE))
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "plan exploded" in str(result.result_details)
        assert not (tmp_path / "hero.txt").exists()

    @pytest.mark.parametrize(
        "failure_policy",
        [None, ProvenanceFailurePolicy.INHERIT_PROJECT_POLICY, ProvenanceFailurePolicy.WARN_AND_CONTINUE],
    )
    def test_plan_exception_keeps_a_save_that_did_not_elect_fail_artifact_save(
        self,
        engine: Engine,
        tmp_path: Path,
        hook: _RecordingHook,
        failure_policy: ProvenanceFailurePolicy | None,
    ) -> None:
        hook.raise_in_plan = True
        result = _write(engine, tmp_path / "hero.txt", provenance=_election(failure_policy))
        assert isinstance(result, WriteFileResultSuccess)
        assert result.provenance is None
        assert (tmp_path / "hero.txt").read_text() == "new content"
        assert isinstance(result.result_details, ResultDetails)
        detail = result.result_details.result_details[0]
        assert "Provenance record failed: the record could not be planned: plan exploded" in detail.message

    def test_capture_exception_counts_as_a_failed_capture(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_capture = True
        result = _write(
            engine, tmp_path / "hero.txt", existing_file_policy=ExistingFilePolicy.FAIL, provenance=_election()
        )
        assert isinstance(result, WriteFileResultFailure)
        assert result.failure_reason == FileIOFailureReason.PROVENANCE_WRITE_FAILED
        assert "capture exploded" in str(result.result_details)
        assert not (tmp_path / "hero.txt").exists()

    def test_capture_exception_under_warn_keeps_the_save(
        self, engine: Engine, tmp_path: Path, hook: _RecordingHook
    ) -> None:
        hook.raise_in_capture = True
        hook.failure_policy = ProvenanceFailurePolicy.WARN_AND_CONTINUE
        result = _write(engine, tmp_path / "hero.txt", provenance=_election())
        assert isinstance(result, WriteFileResultSuccess)
        assert (tmp_path / "hero.txt").read_text() == "new content"
