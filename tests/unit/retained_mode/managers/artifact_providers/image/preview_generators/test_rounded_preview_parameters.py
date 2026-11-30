"""Tests for the rounded preview parameter model."""

import pytest
from pydantic import ValidationError

from griptape_nodes.retained_mode.managers.artifact_providers.image.preview_generators.rounded_preview_parameters import (
    RoundedPreviewParameters,
)


class TestPILRoundedPreviewGeneratorParameters:
    def test_invalid_max_width_zero(self) -> None:
        """Test that zero max_width raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate({"max_width": 0, "max_height": 100, "corner_radius_percent": 2.0})

    def test_invalid_max_width_too_large(self) -> None:
        """Test that max_width > 8192 raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate(
                {"max_width": 8193, "max_height": 100, "corner_radius_percent": 2.0}
            )

    def test_max_width_string_coercion(self) -> None:
        """Test that string max_width is coerced to int (Pydantic feature)."""
        params = RoundedPreviewParameters.model_validate(
            {"max_width": "100", "max_height": 100, "corner_radius_percent": 2.0}
        )
        # Pydantic should coerce string "100" to int 100
        assert params.max_width == 100  # noqa: PLR2004

    def test_invalid_max_height_negative(self) -> None:
        """Test that negative max_height raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate(
                {"max_width": 100, "max_height": -100, "corner_radius_percent": 2.0}
            )

    def test_invalid_max_height_zero(self) -> None:
        """Test that zero max_height raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate({"max_width": 100, "max_height": 0, "corner_radius_percent": 2.0})

    def test_invalid_max_height_too_large(self) -> None:
        """Test that max_height > 8192 raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate(
                {"max_width": 100, "max_height": 8193, "corner_radius_percent": 2.0}
            )

    def test_invalid_corner_radius_percent_negative(self) -> None:
        """Test that negative corner_radius_percent raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate(
                {"max_width": 100, "max_height": 100, "corner_radius_percent": -1.0}
            )

    def test_invalid_corner_radius_percent_too_large(self) -> None:
        """Test that corner_radius_percent > 10 raises ValidationError."""
        with pytest.raises(ValidationError):
            RoundedPreviewParameters.model_validate(
                {"max_width": 100, "max_height": 100, "corner_radius_percent": 11.0}
            )

    def test_corner_radius_percent_string_coercion(self) -> None:
        """Test that string corner_radius_percent is coerced to float (Pydantic feature)."""
        params = RoundedPreviewParameters.model_validate(
            {"max_width": 100, "max_height": 100, "corner_radius_percent": "2.0"}
        )
        # Pydantic should coerce string "2.0" to float 2.0
        assert params.corner_radius_percent == 2.0  # noqa: PLR2004
