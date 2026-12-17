"""Wrapper that makes fileseq read every hyphen as part of the file name.

fileseq reads a hyphen before the frame number as a minus sign (`shot-0001.png` is
frame -1 of `shot`) or a range delimiter (`PF0044-####.png` fails to parse).
`LiteralHyphenFileSequence` hides every hyphen from fileseq, then puts it back.
"""

from collections.abc import Iterable
from typing import Any

from fileseq import constants as fileseq_constants
from fileseq import exceptions as fileseq_exceptions
from fileseq.filesequence import FileSequence
from fileseq.frameset import FrameSet

# Hyphens are hidden by escaping, so any name round trips exactly. fileseq accepts
# letters in every part of a pattern and only splits names at padding tokens, digits,
# dots and directory separators, never between two letters, so an escape pair always stays
# inside one piece. `Q` is not part of any padding token (`#`, `@`, `%04d`, `$F4`).
_HYPHEN = "-"
_ESCAPE = "Q"
_ESCAPED_ESCAPE = "QZ"
_ESCAPED_HYPHEN = "QX"


class LiteralHyphenFileSequence:
    """A fileseq sequence in which a hyphen is always part of the name.

    Negative frame numbers and frame ranges such as `1-100` are not supported. The
    wrapped fileseq object holds escaped text, so every string a method
    returns goes through `_show_hyphens`; that is why only the methods the engine uses
    are exposed, under fileseq's names.
    """

    def __init__(self, seq: FileSequence) -> None:
        """Wrap a fileseq sequence built from hyphen-free text; the factories build these."""
        self._seq = seq

    def basename(self) -> str:
        """Return the text before the padding, including any trailing hyphen."""
        return self._show_hyphens(self._seq.basename())

    def extension(self) -> str:
        """Return the text after the padding, including the leading dot."""
        return self._show_hyphens(self._seq.extension())

    def padding(self) -> str:
        """Return the padding token, such as `####`."""
        return self._show_hyphens(self._seq.padding())

    def zfill(self) -> int:
        """Return the zero-padded width of the frame number."""
        return self._seq.zfill()

    def frameSet(self) -> FrameSet | None:
        """Return the frame numbers in the sequence, or None if it has none."""
        return self._seq.frameSet()

    def frame(self, frame: int | str) -> str:
        """Return the full path of the file for `frame`."""
        return self._show_hyphens(self._seq.frame(frame))

    @classmethod
    def from_pattern(
        cls, pattern: str, pad_style: Any = fileseq_constants.PAD_STYLE_HASH1
    ) -> "LiteralHyphenFileSequence":
        """Parse a template such as `PF0044-####.png`.

        Raises:
            fileseq.exceptions.ParseException: If `pattern` is not a valid template.
        """
        try:
            seq = FileSequence(cls._hide_hyphens(pattern), pad_style=pad_style)
        except fileseq_exceptions.ParseException:
            msg = f"Failed to parse FileSequence: {pattern!r}"
            # Drop fileseq's exception from the chain, since its message may include the
            # escaped pattern.
            raise fileseq_exceptions.ParseException(msg) from None
        return cls(seq)

    @classmethod
    def find_sequences_in_list(
        cls,
        paths: Iterable[Any],
        pad_style: Any = fileseq_constants.PAD_STYLE_HASH1,
    ) -> list["LiteralHyphenFileSequence"]:
        """Group file paths into sequences."""
        hidden = [cls._hide_hyphens(str(path)) for path in paths]
        found = FileSequence.findSequencesInList(hidden, pad_style=pad_style)
        return [cls(seq) for seq in found]

    @staticmethod
    def _hide_hyphens(text: str) -> str:
        """Escape `text` so it holds no hyphen.

        Every `Q` in the result starts a pair whose second letter is `Z` or `X`, so each
        `QX` is an escaped hyphen. `Q` is escaped first so the hyphens' `Q`s are not.
        """
        return text.replace(_ESCAPE, _ESCAPED_ESCAPE).replace(_HYPHEN, _ESCAPED_HYPHEN)

    @staticmethod
    def _show_hyphens(text: str) -> str:
        """Undo `_hide_hyphens`.

        Hyphens are restored first so an original `QX` (hidden as `QZX`) is not read as one.
        """
        return text.replace(_ESCAPED_HYPHEN, _HYPHEN).replace(_ESCAPED_ESCAPE, _ESCAPE)
