"""The provenance record format: reading the records already on disk, and the by-path layout."""

from __future__ import annotations

import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from griptape_nodes.retained_mode.file_metadata import provenance_record
from griptape_nodes.retained_mode.file_metadata.provenance_record import (
    OUTSIDE_WORKSPACE_DIR,
    SERIALIZED_NODE_FORMAT,
    artifact_path_for_mirror,
    by_hash_dir_relative_path,
    by_hash_relative_path,
    by_path_macro_variables,
    dump_pointer_yaml,
    dump_record_yaml,
    generate_record_id,
    hash_hex_from_content_hash,
    is_reader_compatible,
    is_valid_record_id,
    latest_record_in,
    load_pointer_yaml,
    load_record_yaml,
    read_pointers,
    read_record_file,
    read_records_for_content_hash,
    read_records_in,
)

_FIXTURE_STORE = (
    Path(__file__).parents[1] / "managers" / "fixtures" / "provenance_workspace" / "griptape-nodes-provenance"
)
_RECORD_FILES = sorted((_FIXTURE_STORE / "by-path").rglob("*.yaml"))
_POINTER_FILES = sorted((_FIXTURE_STORE / "by-hash").rglob("*.yaml"))
_MADE_IMAGE_HASH = "blake2b-256:6047963322315c41541387bea2b2ccb8037569d6f6527c48ffb35b2785b24d93"
_WORKSPACE = Path("/home/artist/workspace")
_RECORD_ID = "20261204T213618168134Z-dd0a9a9e"
_MADE_IMAGE_RECORD_DIR = _FIXTURE_STORE / "by-path" / "outputs" / "images" / "made_image_v001.png"
# A record a loop wrote: it names the engines and the loop pass that made the file.
_LOOP_PASS_RECORD_FILE = Path(__file__).parent / "fixtures" / "loop_pass_record.yaml"


class TestRecordsOnDisk:
    def test_fixture_store_has_records_and_pointers(self) -> None:
        assert len(_RECORD_FILES) == 4  # noqa: PLR2004
        assert len(_POINTER_FILES) == 4  # noqa: PLR2004

    @pytest.mark.parametrize("record_file", _RECORD_FILES, ids=lambda p: p.parent.name)
    def test_each_record_loads_and_round_trips(self, record_file: Path) -> None:
        record = load_record_yaml(record_file.read_text(encoding="utf-8"))

        assert record.record_id == record_file.stem
        assert record.artifact.file_name == record_file.parent.name
        assert load_record_yaml(dump_record_yaml(record)) == record

    def test_serialized_node_payload_carries_the_commands_format(self) -> None:
        record_file = next(p for p in _RECORD_FILES if p.parent.name == "made_image_v001.png")

        record = load_record_yaml(record_file.read_text(encoding="utf-8"))

        assert record.payload.serialized_node is not None
        assert record.payload.serialized_node.format == SERIALIZED_NODE_FORMAT
        assert record.artifact.content_hash == _MADE_IMAGE_HASH

    def test_full_snapshot_record_embeds_the_workflow_file(self) -> None:
        record_file = next(p for p in _RECORD_FILES if p.parent.name == "tone_v001.wav")

        record = load_record_yaml(record_file.read_text(encoding="utf-8"))

        assert record.payload.serialized_workflow is not None
        assert record.payload.serialized_workflow.workflow_file_content

    def test_source_link_names_the_parent_record(self) -> None:
        record_file = next(p for p in _RECORD_FILES if p.parent.name == "edited_image_v001.png")

        record = load_record_yaml(record_file.read_text(encoding="utf-8"))

        assert [source.record_id for source in record.sources] == ["20261204T213618168134Z-dd0a9a9e"]

    @pytest.mark.parametrize("pointer_file", _POINTER_FILES, ids=lambda p: p.stem)
    def test_each_pointer_names_an_existing_record(self, pointer_file: Path) -> None:
        pointer = load_pointer_yaml(pointer_file.read_text(encoding="utf-8"))

        assert (_FIXTURE_STORE / pointer.record).is_file()
        assert load_pointer_yaml(dump_pointer_yaml(pointer)) == pointer

    def test_loop_pass_record_names_the_engines_and_the_pass(self) -> None:
        record = load_record_yaml(_LOOP_PASS_RECORD_FILE.read_text(encoding="utf-8"))

        assert record.recorded_by is not None
        assert record.recorded_by.engine_name == "cozy-newt"
        assert record.ran_on == record.recorded_by
        assert record.loop_passes is not None
        assert [
            (loop_pass.loop_node, loop_pass.index, loop_pass.count, loop_pass.item) for loop_pass in record.loop_passes
        ] == [("For Each Subject", 0, 4, "a fox")]
        assert record.artifact.machine is None
        assert load_record_yaml(dump_record_yaml(record)) == record

    def test_dump_explains_the_engines_and_the_loop_passes(self) -> None:
        record = load_record_yaml(_LOOP_PASS_RECORD_FILE.read_text(encoding="utf-8"))

        dumped = dump_record_yaml(record)

        assert "# The engine that wrote this record, and the computer it runs on." in dumped
        assert "# The engine that saved the file, and the computer it runs on." in dumped
        assert "# The loop passes that made this file, outermost first." in dumped

    def test_workflow_file_is_a_readable_block(self) -> None:
        record_file = next(p for p in _RECORD_FILES if p.parent.name == "tone_v001.wav")
        record = load_record_yaml(record_file.read_text(encoding="utf-8"))

        dumped = dump_record_yaml(record)

        assert '"workflow_file_content": |' in dumped
        assert "\\n" not in dumped.split('"workflow_file_content": |', 1)[1].split('"workflow_file_hash"', 1)[0]

    def test_a_field_from_a_newer_minor_version_is_ignored(self) -> None:
        text = _RECORD_FILES[0].read_text(encoding="utf-8")
        newer = text.replace('"schema_version": "1.0.0"', '"schema_version": "1.4.0"\n"added_in_1_4": "x"', 1)

        record = load_record_yaml(newer)

        assert record.schema_version == "1.4.0"
        assert "added_in_1_4" not in record.model_dump()

    def test_dumped_strings_are_double_quoted(self) -> None:
        record = load_record_yaml(_RECORD_FILES[0].read_text(encoding="utf-8"))

        assert f'"record_id": "{record.record_id}"' in dump_record_yaml(record)

    def test_invalid_yaml_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Not valid YAML"):
            load_record_yaml("record_id: [unclosed")

    def test_missing_required_fields_raise_value_error(self) -> None:
        with pytest.raises(ValueError, match="record_id"):
            load_record_yaml('"schema_version": "1.0.0"')


class TestReadingTheStore:
    @pytest.fixture
    def record_dir(self, tmp_path: Path) -> Path:
        """A copy of made_image_v001.png's record folder, with its one record."""
        record_dir = tmp_path / "made_image_v001.png"
        shutil.copytree(_MADE_IMAGE_RECORD_DIR, record_dir)
        return record_dir

    def test_reads_a_record_file_and_names_it(self, record_dir: Path) -> None:
        record_file = record_dir / f"{_RECORD_ID}.yaml"

        loaded = read_record_file(record_file)

        assert loaded is not None
        assert loaded.record.record_id == _RECORD_ID
        assert loaded.path == record_file

    def test_a_record_from_a_newer_major_version_is_skipped(self, record_dir: Path) -> None:
        record_file = record_dir / f"{_RECORD_ID}.yaml"
        text = record_file.read_text(encoding="utf-8")
        record_file.write_text(text.replace('"schema_version": "1.0.0"', '"schema_version": "2.0.0"'), encoding="utf-8")

        assert read_record_file(record_file) is None

    def test_a_folder_reads_newest_first_skipping_what_isnt_a_record(self, record_dir: Path) -> None:
        newer_id = "20261205T000000000000Z-00000000"
        newer = (record_dir / f"{_RECORD_ID}.yaml").read_text(encoding="utf-8").replace(_RECORD_ID, newer_id)
        (record_dir / f"{newer_id}.yaml").write_text(newer, encoding="utf-8")
        (record_dir / "20261206T000000000000Z-00000000.yaml").write_text("not: [a record", encoding="utf-8")

        assert [loaded.record.record_id for loaded in read_records_in(record_dir)] == [newer_id, _RECORD_ID]
        latest = latest_record_in(record_dir)
        assert latest is not None
        assert latest.record.record_id == newer_id

    def test_a_yaml_file_not_named_for_a_record_is_left_out(self, record_dir: Path) -> None:
        old_record = (record_dir / f"{_RECORD_ID}.yaml").read_text(encoding="utf-8")
        (record_dir / "backup.yaml").write_text(old_record, encoding="utf-8")
        (record_dir / f"._{_RECORD_ID}.yaml").write_text(old_record, encoding="utf-8")

        assert [loaded.path.name for loaded in read_records_in(record_dir)] == [f"{_RECORD_ID}.yaml"]
        latest = latest_record_in(record_dir)
        assert latest is not None
        assert latest.path.name == f"{_RECORD_ID}.yaml"

    def test_a_name_too_long_for_the_filesystem_has_no_records(self, tmp_path: Path) -> None:
        too_long = tmp_path / ("a" * 300)

        assert read_records_in(too_long) == []
        assert latest_record_in(too_long) is None
        assert read_record_file(too_long / f"{_RECORD_ID}.yaml") is None

    def test_the_os_is_handed_the_long_path_form_and_callers_get_the_path_asked_about(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # On Windows the writer reaches a deep record only through its \\?\ form; here "/long-form" stands in for it.
        real_store = tmp_path / "store"
        shutil.copytree(_FIXTURE_STORE, real_store)
        asked_store = Path("/long-form")

        def io_form(path: str | Path) -> Path:
            relative = Path(path).relative_to(asked_store)
            return real_store / relative

        monkeypatch.setattr(provenance_record, "canonicalize_for_io", io_form)
        asked_dir = asked_store / "by-path" / "outputs" / "images" / "made_image_v001.png"
        asked_file = asked_dir / f"{_RECORD_ID}.yaml"

        assert [loaded.path for loaded in read_records_in(asked_dir)] == [asked_file]
        latest = latest_record_in(asked_dir)
        assert latest is not None
        assert latest.path == asked_file
        by_hash = read_records_for_content_hash(asked_store, _MADE_IMAGE_HASH)
        assert [loaded.path for loaded in by_hash] == [asked_file]
        assert len(read_pointers(asked_store)) == len(_POINTER_FILES)

    def test_a_record_using_yaml_aliases_is_refused(self, record_dir: Path) -> None:
        # Nested aliases load as shared references, then expand exponentially once the record is dumped.
        record_file = record_dir / f"{_RECORD_ID}.yaml"
        aliased = record_file.read_text(encoding="utf-8") + 'aliased: &once ["x"]\nagain: *once\n'
        record_file.write_text(aliased, encoding="utf-8")

        with pytest.raises(ValueError, match="aliases"):
            load_record_yaml(aliased)
        assert read_record_file(record_file) is None

    def test_a_missing_folder_has_no_records(self, tmp_path: Path) -> None:
        assert read_records_in(tmp_path / "missing") == []
        assert latest_record_in(tmp_path / "missing") is None

    def test_a_content_hash_leads_to_its_record(self) -> None:
        records = read_records_for_content_hash(_FIXTURE_STORE, _MADE_IMAGE_HASH)

        assert [loaded.record.record_id for loaded in records] == [_RECORD_ID]
        assert (
            records[0].path
            == _FIXTURE_STORE / "by-path" / "outputs" / "images" / "made_image_v001.png" / f"{_RECORD_ID}.yaml"
        )

    def test_reads_every_pointer_in_the_store(self) -> None:
        pointers = read_pointers(_FIXTURE_STORE)

        assert sorted(pointer.record for pointer in pointers) == [
            record_file.relative_to(_FIXTURE_STORE).as_posix() for record_file in _RECORD_FILES
        ]

    def test_a_pointer_not_named_for_a_record_is_not_one(self, tmp_path: Path) -> None:
        store = tmp_path / "store"
        shutil.copytree(_FIXTURE_STORE, store)
        pointer_file = next((store / "by-hash").rglob(f"{_RECORD_ID}.yaml"))
        shutil.copy(pointer_file, pointer_file.with_name("backup.yaml"))

        assert len(read_pointers(store)) == len(_POINTER_FILES)

    def test_a_store_without_pointers_has_none(self, tmp_path: Path) -> None:
        assert read_pointers(tmp_path) == []

    def test_a_malformed_content_hash_is_refused(self) -> None:
        with pytest.raises(ValueError, match="valid digest"):
            read_records_for_content_hash(_FIXTURE_STORE, "blake2b-256:not-hex")


class TestByHashPaths:
    def test_pointer_path_shards_on_the_digest(self) -> None:
        digest = _MADE_IMAGE_HASH.split(":")[1]

        assert by_hash_dir_relative_path(_MADE_IMAGE_HASH) == f"by-hash/60/{digest}"
        assert by_hash_relative_path(_MADE_IMAGE_HASH, _RECORD_ID) == f"by-hash/60/{digest}/{_RECORD_ID}.yaml"
        assert hash_hex_from_content_hash(_MADE_IMAGE_HASH) == digest

    @pytest.mark.parametrize(
        "content_hash",
        [
            "sha256:" + "0" * 64,
            "blake2b-256:" + "0" * 63,
            "blake2b-256:" + "A" * 64,
            "blake2b-256:../../../../../../../../../../../../../../../../../../../../../etc",
        ],
        ids=["wrong-algorithm", "short", "uppercase", "traversal"],
    )
    def test_rejects_a_hash_that_is_not_a_digest(self, content_hash: str) -> None:
        with pytest.raises(ValueError, match="Content hash"):
            by_hash_dir_relative_path(content_hash)

    @pytest.mark.parametrize(
        "record_id",
        ["../../etc/passwd", "20261204T213618168134Z-dd0a9a9", "20261204T213618168134Z-DD0A9A9E", ""],
        ids=["traversal", "short", "uppercase", "empty"],
    )
    def test_rejects_a_record_id_generate_record_id_would_not_make(self, record_id: str) -> None:
        assert not is_valid_record_id(record_id)
        with pytest.raises(ValueError, match="not a provenance record id"):
            by_hash_relative_path(_MADE_IMAGE_HASH, record_id)


class TestSchemaCompatibility:
    @pytest.mark.parametrize(
        ("version", "readable"), [("1.0.0", True), ("1.7.2", True), ("2.0.0", False), ("x", False)]
    )
    def test_reads_only_the_same_major(self, version: str, *, readable: bool) -> None:
        assert is_reader_compatible(version) is readable

    def test_record_ids_sort_by_time(self) -> None:
        earlier = generate_record_id(datetime(2026, 1, 1, tzinfo=UTC))
        later = generate_record_id(datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC))

        assert earlier < later
        assert earlier.startswith("20260101T000000000000Z-")
        assert is_valid_record_id(earlier)

    def test_record_ids_in_the_same_microsecond_differ(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)

        assert len({generate_record_id(now) for _ in range(100)}) == 100  # noqa: PLR2004


class TestByPathLayout:
    @pytest.mark.parametrize(
        ("artifact_path", "folders"),
        # (drive_volume_mount, source_relative_path, source_file_name): the folders the record lands in.
        [
            ("/home/artist/workspace/outputs/a.png", (None, "outputs", "a.png")),
            ("/home/artist/workspace/a.png", (None, None, "a.png")),
            (
                f"/home/artist/workspace/{OUTSIDE_WORKSPACE_DIR}/a.png",
                (None, f"_{OUTSIDE_WORKSPACE_DIR}", "a.png"),
            ),
            ("/outputs/x.png", (f"{OUTSIDE_WORKSPACE_DIR}/root", "outputs", "x.png")),
            ("/Volumes/Ext/renders/x.png", (f"{OUTSIDE_WORKSPACE_DIR}/Volumes/Ext", "renders", "x.png")),
            ("/mnt/a.png", (f"{OUTSIDE_WORKSPACE_DIR}/root", "mnt", "a.png")),
            ("C:/renders/x.png", (f"{OUTSIDE_WORKSPACE_DIR}/C", "renders", "x.png")),
            ("//server/share/dir/x.png", (f"{OUTSIDE_WORKSPACE_DIR}/unc/server/share", "dir", "x.png")),
        ],
        ids=["workspace", "workspace-root", "escaped", "system-root", "volume", "mount-root", "drive", "unc"],
    )
    def test_folders_invert_to_the_artifact_path(
        self, artifact_path: str, folders: tuple[str | None, str | None, str]
    ) -> None:
        assert by_path_macro_variables(Path(artifact_path), _WORKSPACE, _RECORD_ID) == _macro_variables(*folders)

        mirror = Path(*[part for part in folders if part is not None])
        assert artifact_path_for_mirror(mirror, _WORKSPACE) == Path(artifact_path)

    @pytest.mark.skipif(sys.platform == "win32", reason="A backslash separates folders in a Windows path.")
    def test_a_backslash_in_a_posix_file_name_stays_in_the_name(self) -> None:
        variables = by_path_macro_variables(Path("/home/artist/workspace/outputs/a\\b.png"), _WORKSPACE, _RECORD_ID)

        assert variables == _macro_variables(None, "outputs", "a\\b.png")

    def test_a_workspace_on_a_network_share_mirrors_workspace_relative(self) -> None:
        workspace = Path("//srv/share/ws")

        variables = by_path_macro_variables(Path("//srv/share/ws/outputs/a.png"), workspace, _RECORD_ID)

        assert variables == _macro_variables(None, "outputs", "a.png")
        assert artifact_path_for_mirror(Path("outputs/a.png"), workspace) == Path("//srv/share/ws/outputs/a.png")

    def test_outside_folder_without_a_location_has_no_path(self) -> None:
        assert artifact_path_for_mirror(Path(OUTSIDE_WORKSPACE_DIR), _WORKSPACE) is None
        assert artifact_path_for_mirror(Path(OUTSIDE_WORKSPACE_DIR, "unc", "server"), _WORKSPACE) is None


def _macro_variables(location: str | None, relative_path: str | None, file_name: str) -> dict[str, str]:
    """The SAVE_ARTIFACT_PROVENANCE variables expected for these folders and `_RECORD_ID`."""
    variables = {"source_file_name": file_name, "provenance_record_id": _RECORD_ID}
    if location is not None:
        variables["drive_volume_mount"] = location
    if relative_path is not None:
        variables["source_relative_path"] = relative_path
    return variables
