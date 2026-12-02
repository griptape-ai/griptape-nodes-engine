"""Tests for LiteralHyphenFileSequence."""

import traceback
from unittest.mock import create_autospec

import pytest
from fileseq import constants as fileseq_constants
from fileseq import exceptions as fileseq_exceptions
from fileseq.filesequence import FileSequence

from griptape_nodes.common.sequences import literal_hyphen_file_sequence
from griptape_nodes.common.sequences.literal_hyphen_file_sequence import LiteralHyphenFileSequence

PAD_STYLE = fileseq_constants.PAD_STYLE_HASH1
ZFILL = 4
ESCAPE = "Q"


def _frames(seq: LiteralHyphenFileSequence) -> list[int]:
    frame_set = seq.frameSet()
    assert frame_set is not None
    return [int(n) for n in frame_set]


class TestFromPattern:
    """A hyphen in a template is always part of the name."""

    @pytest.mark.parametrize(
        ("template", "basename", "first_frame", "extension"),
        [
            ("PF0044-####.png", "PF0044-", "PF0044-0001.png", ".png"),
            ("PF0044-%04d.png", "PF0044-", "PF0044-0001.png", ".png"),
            ("PF0044-$F4.png", "PF0044-", "PF0044-0001.png", ".png"),
            ("PF0044-@@@@.png", "PF0044-", "PF0044-0001.png", ".png"),
            (
                "/proj/shot-010/comp-v2/PF0044-####.exr",
                "PF0044-",
                "/proj/shot-010/comp-v2/PF0044-0001.exr",
                ".exr",
            ),
            ("my-shot-010-####.exr", "my-shot-010-", "my-shot-010-0001.exr", ".exr"),
            ("PF0044-####", "PF0044-", "PF0044-0001", ""),
            ("render_####_beauty.exr", "render_", "render_0001_beauty.exr", "_beauty.exr"),
            ("shot-####_left.png", "shot-", "shot-0001_left.png", "_left.png"),
            ("shot-####-left.png", "shot-", "shot-0001-left.png", "-left.png"),
            ("shot_####_left.png", "shot_", "shot_0001_left.png", "_left.png"),
            ("a.####.v1-2.exr", "a.", "a.0001.v1-2.exr", ".v1-2.exr"),
            ("a.####.tar-gz", "a.", "a.0001.tar-gz", ".tar-gz"),
        ],
    )
    def test_hyphen_kept_in_name(self, template: str, basename: str, first_frame: str, extension: str) -> None:
        seq = LiteralHyphenFileSequence.from_pattern(template, pad_style=PAD_STYLE)
        assert seq.basename() == basename
        assert seq.frame(1) == first_frame
        assert seq.zfill() == ZFILL
        assert seq.extension() == extension

    @pytest.mark.parametrize(
        "template",
        [
            "PF0044-####.png",
            "/proj/shot-010/comp-v2/PF0044-%04d.exr",
            "a.####.v1-2.exr",
            "shot-####-left.png",
            "my-shot-010-@@@@.exr",
            "PF0044-$F4.exr",
        ],
    )
    def test_no_output_shows_the_escape(self, template: str) -> None:
        seq = LiteralHyphenFileSequence.from_pattern(template, pad_style=PAD_STYLE)
        outputs = [seq.basename(), seq.extension(), seq.padding(), seq.frame(1)]
        assert all(ESCAPE not in output for output in outputs)

    @pytest.mark.parametrize(
        ("template", "basename", "extension", "padding", "first_frame"),
        [
            ("QX-####.exr", "QX-", ".exr", "####", "QX-0001.exr"),
            ("QZ-####.exr", "QZ-", ".exr", "####", "QZ-0001.exr"),
            ("Q-####.exr", "Q-", ".exr", "####", "Q-0001.exr"),
            ("QQ-####.exr", "QQ-", ".exr", "####", "QQ-0001.exr"),
            ("QJZWKVP-a.####.exr", "QJZWKVP-a.", ".exr", "####", "QJZWKVP-a.0001.exr"),
            ("-QX-####.exr", "-QX-", ".exr", "####", "-QX-0001.exr"),
            ("shot.####.QZX.exr", "shot.", ".QZX.exr", "####", "shot.0001.QZX.exr"),
            ("a.####.tar-gz", "a.", ".tar-gz", "####", "a.0001.tar-gz"),
            ("Q####.exr", "Q", ".exr", "####", "Q0001.exr"),
            ("####Q.exr", "", "Q.exr", "####", "0001Q.exr"),
            ("shot.$F4Q.exr", "shot.", "Q.exr", "$F4", "shot.0001Q.exr"),
            ("Q%04d.exr", "Q", ".exr", "%04d", "Q0001.exr"),
            ("/QX-dir/Q-####.exr", "Q-", ".exr", "####", "/QX-dir/Q-0001.exr"),
        ],
    )
    def test_names_containing_the_escape_round_trip(
        self, template: str, basename: str, extension: str, padding: str, first_frame: str
    ) -> None:
        seq = LiteralHyphenFileSequence.from_pattern(template, pad_style=PAD_STYLE)
        assert seq.basename() == basename
        assert seq.extension() == extension
        assert seq.padding() == padding
        assert seq.frame(1) == first_frame

    def test_parse_failure_reports_original_pattern(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed parse names only the caller's pattern, in the message and in tracebacks."""
        pattern = "shot-####.exr"
        hidden_pattern = "shotQX####.exr"
        # fileseq is stubbed so the test doesn't depend on which templates a fileseq version rejects.
        stub = create_autospec(
            FileSequence,
            side_effect=fileseq_exceptions.ParseException(f"bad pattern {hidden_pattern}"),
        )
        monkeypatch.setattr(literal_hyphen_file_sequence, "FileSequence", stub)

        with pytest.raises(fileseq_exceptions.ParseException) as exc_info:
            LiteralHyphenFileSequence.from_pattern(pattern, pad_style=PAD_STYLE)

        exc = exc_info.value
        assert str(exc) == f"Failed to parse FileSequence: {pattern!r}"
        assert exc.__cause__ is None
        assert exc.__suppress_context__ is True
        formatted = "".join(traceback.format_exception(exc))
        assert "QX" not in formatted
        assert hidden_pattern not in formatted
        stub.assert_called_once_with(hidden_pattern, pad_style=PAD_STYLE)


class TestFindSequencesInList:
    """A hyphen in a listed name is always part of the name."""

    @pytest.mark.parametrize(
        ("names", "basename", "frames", "zfill"),
        [
            (["shot-0001.png", "shot-0002.png"], "shot-", [1, 2], 4),
            (["2024-01-15.png", "2024-01-16.png"], "2024-01-", [15, 16], 2),
            (["render.-0001.png", "render.-0002.png"], "render.-", [1, 2], 4),
        ],
    )
    def test_groups_hyphenated_names(self, names: list[str], basename: str, frames: list[int], zfill: int) -> None:
        sequences = LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE)
        assert len(sequences) == 1
        seq = sequences[0]
        assert isinstance(seq, LiteralHyphenFileSequence)
        assert seq.basename() == basename
        assert _frames(seq) == frames
        assert seq.zfill() == zfill

    def test_double_hyphen_name_is_separate_sequence(self) -> None:
        names = ["file--001.png", "file-000.png", "file-001.png"]
        sequences = LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE)
        found = {seq.basename(): _frames(seq) for seq in sequences}
        assert len(sequences) == len(found)
        assert found == {"file-": [0, 1], "file--": [1]}


class TestListingOutputs:
    @pytest.mark.parametrize(
        "names",
        [
            ["shot-0001.png", "shot-0002.png"],
            ["/proj/shot-010/a-v2.0001.exr", "/proj/shot-010/a-v2.0002.exr"],
            ["file--001.png", "file-000.png", "file-001.png"],
            ["a.0001.v1-2.exr", "a.0002.v1-2.exr"],
        ],
    )
    def test_no_output_shows_the_escape(self, names: list[str]) -> None:
        for seq in LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE):
            outputs = [seq.basename(), seq.extension(), seq.padding(), seq.frame(1)]
            assert all(ESCAPE not in output for output in outputs)

    @pytest.mark.parametrize(
        ("names", "basename", "frames"),
        [
            (["QX-0001.exr", "QX-0002.exr"], "QX-", [1, 2]),
            (["QZ-0001.exr", "QZ-0002.exr"], "QZ-", [1, 2]),
            (["QJZWKVP-a.0001.exr", "QJZWKVP-a.0002.exr"], "QJZWKVP-a.", [1, 2]),
        ],
    )
    def test_names_containing_the_escape_round_trip(self, names: list[str], basename: str, frames: list[int]) -> None:
        (seq,) = LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE)
        assert seq.basename() == basename
        assert _frames(seq) == frames
        assert seq.frame(1) == names[0]

    @pytest.mark.parametrize("names", [["Q0001.exr", "Q0002.exr"], ["a.0001.Q1", "a.0002.Q1"]])
    def test_names_with_escape_and_no_hyphen_group_like_fileseq(self, names: list[str]) -> None:
        raw = FileSequence.findSequencesInList(names, pad_style=PAD_STYLE)
        wrapped = LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE)
        assert len(wrapped) == len(raw)
        for wrapped_seq, raw_seq in zip(wrapped, raw, strict=True):
            assert wrapped_seq.basename() == raw_seq.basename()
            assert wrapped_seq.extension() == raw_seq.extension()
            assert wrapped_seq.zfill() == raw_seq.zfill()
            assert wrapped_seq.frameSet() == raw_seq.frameSet()

    def test_hyphenated_extension_is_kept(self) -> None:
        names = ["a.0001.v1-2.exr", "a.0002.v1-2.exr"]
        (seq,) = LiteralHyphenFileSequence.find_sequences_in_list(names, pad_style=PAD_STYLE)
        assert seq.extension() == ".v1-2.exr"
        assert seq.frame(1) == "a.0001.v1-2.exr"


class TestUnsupportedMethods:
    def test_unsupported_method_does_not_exist(self) -> None:
        seq = LiteralHyphenFileSequence.from_pattern("render.####.png", pad_style=PAD_STYLE)
        with pytest.raises(AttributeError):
            seq.setFrameRange("1-10")  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
