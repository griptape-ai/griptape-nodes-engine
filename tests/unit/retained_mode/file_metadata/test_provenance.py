"""Tests for the content hash a provenance record names."""

import os
import re
from pathlib import Path

from griptape_nodes.retained_mode.file_metadata.provenance import (
    CONTENT_HASH_ALGORITHM,
    CONTENT_HASH_HEX_LENGTH,
    hash_content,
    hash_file,
)


class TestContentHash:
    def test_names_its_algorithm_and_a_full_length_hex_digest(self) -> None:
        content_hash = hash_content(b"pixels")

        algorithm, hex_digest = content_hash.split(":")
        assert algorithm == CONTENT_HASH_ALGORITHM == "blake2b-256"
        assert re.fullmatch(f"[0-9a-f]{{{CONTENT_HASH_HEX_LENGTH}}}", hex_digest)

    def test_identical_bytes_hash_identically(self) -> None:
        assert hash_content(b"pixels") == hash_content(b"pixels")
        assert hash_content(b"pixels") != hash_content(b"pixel!")

    def test_hashing_a_file_in_chunks_matches_hashing_its_bytes(self, tmp_path: Path) -> None:
        data = os.urandom(3 * 1024 * 1024 + 7)
        path = tmp_path / "big.bin"
        path.write_bytes(data)

        assert hash_file(path) == hash_content(data)
