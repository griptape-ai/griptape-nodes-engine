"""Tests for the standard thumbnail parameter model."""

import pytest
from pydantic import ValidationError

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.thumbnail_parameters import (
    ThumbnailParameters,
)


class TestThumbnailGeneratorParameterValidation:
    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            pytest.param({"max_width": 1024, "max_height": 768}, {"max_width": 1024, "max_height": 768}, id="valid"),
            pytest.param({"max_width": 1024}, {"max_width": 1024, "max_height": 1024}, id="missing-key"),
            # Ignore extra fields for compatibility with old configs: https://github.com/griptape-ai/griptape-nodes-engine/issues/3980
            pytest.param(
                {"max_width": 1024, "max_height": 768, "unknown_param": 42},
                {"max_width": 1024, "max_height": 768},
                id="extra-key",
            ),
        ],
    )
    def test_valid_parameters(self, params: dict[str, int], expected: dict[str, int]) -> None:
        validated_params = ThumbnailParameters.model_validate(params)

        assert validated_params.model_dump() == expected
        assert not hasattr(validated_params, "unknown_param")

    @pytest.mark.parametrize(
        ("params", "error_type"),
        [
            pytest.param({"max_width": "not_a_number", "max_height": 768}, None, id="invalid-type"),
            pytest.param({"max_width": -100, "max_height": 768}, "greater_than", id="negative-value"),
        ],
    )
    def test_invalid_parameters(self, params: dict[str, int | str], error_type: str | None) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ThumbnailParameters.model_validate(params)

        errors = exc_info.value.errors()
        assert len(errors) >= 1
        assert any(error["loc"][0] == "max_width" for error in errors)
        if error_type is not None:
            assert any(error["loc"][0] == "max_width" and error_type in error["type"] for error in errors)
