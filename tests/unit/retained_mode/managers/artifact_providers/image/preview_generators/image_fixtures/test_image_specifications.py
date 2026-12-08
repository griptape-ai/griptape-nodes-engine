"""Loader wiring, declarative schema and cross-field constraints."""

from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError
from ruamel.yaml.constructor import DuplicateKeyError

from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    Expectations,
    ImageSpecification,
    Specification,
    expand_cases,
    load_rounded_specifications,
    load_specifications,
    load_thumbnail_specifications,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.window_data import (
    window_specification_data,
)


def specification_data() -> dict:
    """Provide one image with an encoded input and thumbnail contract."""
    return {
        "schema_version": 1,
        "images": [
            {
                "id": "red",
                "source": {
                    "dimensions": {"width": 8, "height": 4},
                    "channels": ["R", "G", "B"],
                    "pixels": {"pattern": "solid", "colour": [1, 0, 0]},
                },
                "variants": [{"id": "png8", "format": "png", "sample_type": "uint8"}],
                "cases": [
                    {
                        "id": "small",
                        "operation": "generate_thumbnail",
                        "inputs": ["png8"],
                        "outputs": [{"format": "png", "expect": {"dimensions": {"width": 4, "height": 2}}}],
                    }
                ],
            }
        ],
    }


def test_schema_declares_discriminated_models() -> None:
    """Pydantic's schema describes required fields and legal format depths."""
    schema = Specification.model_json_schema()
    definitions = schema["$defs"]
    source = definitions["Source"]["properties"]["pixels"]
    checks = definitions["PixelChecks"]["properties"]["checks"]["items"]
    variants = definitions["ImageSpecification"]["properties"]["variants"]["items"]
    assert source["discriminator"]["propertyName"] == "pattern"
    assert checks["discriminator"]["propertyName"] == "kind"
    assert variants["discriminator"]["propertyName"] == "format"
    solid = definitions["SolidPattern"]
    assert "colour" in solid["required"]
    assert "axis" not in solid["properties"]
    jpeg = definitions["JpegVariant"]["properties"]["sample_type"]
    assert jpeg["const"] == "uint8"


def test_repository_specification_expands_in_filename_order() -> None:
    """Pin the expanded thumbnail case count and check filename order."""
    specification = load_thumbnail_specifications()
    cases = expand_cases(specification)
    expected_case_count = 310
    assert len(cases) == expected_case_count
    assert cases == expand_cases(specification)
    assert cases[0].id == "alpha_edge_black/png8/resize/png"
    assert cases[73].id == "small_square/png8/square-bounds/webp"
    assert cases[150].id == "orientation/orientation_6/orientation_6/png"
    assert cases[232].id == "one_bit/png1/square-bounds/jpg"
    assert cases[-1].id == "alpha/png8/no-upscaling/webp"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("source", "channels"), ["R", "R", "B"]),
        (("source", "pixels", "colour"), [1]),
        (("source", "alpha_association"), "straight"),
        (("cases", 0, "inputs"), ["missing"]),
        (("cases", 0, "inputs"), ["png8", "png8"]),
        (("variants", 0, "sample_type"), "uint1"),
        (("cases", 0, "outputs", 0, "expect"), {}),
        (("cases", 0, "outputs", 0, "expect", "encoding"), {}),
        (("cases", 0, "outputs", 0, "expect", "metadata"), {"present": ["key"], "absent": ["key"]}),
    ],
)
def test_cross_field_constraints(path: tuple, value: object) -> None:
    """Retain checks for rules that require relationships between fields."""
    data = specification_data()
    parent = data["images"][0]
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(ValidationError):
        Specification.model_validate(data)


@pytest.mark.parametrize("collection", ["images", "variants", "cases", "outputs"])
def test_duplicate_identifiers(collection: str) -> None:
    """Duplicate identifiers cannot produce ambiguous fixture or test names."""
    data = specification_data()
    collections = {
        "images": data["images"],
        "variants": data["images"][0]["variants"],
        "cases": data["images"][0]["cases"],
        "outputs": data["images"][0]["cases"][0]["outputs"],
    }
    values = collections[collection]
    values.append(deepcopy(values[0]))
    with pytest.raises(ValidationError):
        Specification.model_validate(data)


def test_loader_rejects_duplicate_yaml_keys(tmp_path: Path) -> None:
    """The YAML reader refuses duplicate keys before model validation."""
    path = tmp_path / "duplicate.yaml"
    path.write_text("schema_version: 1\nschema_version: 1\nimages: []\n", encoding="utf-8")
    with pytest.raises(DuplicateKeyError):
        load_specifications(path)


@pytest.mark.parametrize(
    ("source", "variant", "radius", "match"),
    [
        ("unknown", "png8", 2, "Unknown rounded preview source"),
        ("red", "unknown", 2, "Unknown rounded preview variant"),
        ("red", "png8", 11, "corner_radius_percent"),
    ],
)
def test_rounded_contract_rejects_invalid_references_and_radius(
    tmp_path: Path, source: str, variant: str, radius: int, match: str
) -> None:
    """Reject unknown source IDs, unknown variants and out-of-range radii."""
    path = tmp_path / "rounded.yaml"
    path.write_text(
        f"schema_version: 1\ncases:\n  - id: example\n    operation: generate_rounded_preview\n"
        f"    source: {source}\n    variant: {variant}\n    parameters: {{corner_radius_percent: {radius}}}\n"
        "    outputs: [{format: png, expect: {dimensions: {width: 8, height: 4}}}]\n",
        encoding="utf-8",
    )
    thumbnails = Specification.model_validate(specification_data())
    with pytest.raises(ValueError, match=match):
        load_rounded_specifications([path], thumbnails)


def test_loader_validates_yaml(tmp_path: Path) -> None:
    """Loaded YAML passes through the Pydantic root model."""
    path = tmp_path / "invalid.yaml"
    path.write_text("schema_version: 2\nimages: []\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_specifications(path)


def test_window_schema_signed_coordinates_and_defaults() -> None:
    """Window positions are signed, but pixel check positions remain local."""
    data = window_specification_data()
    specification = ImageSpecification.model_validate(data)
    source = specification.source
    assert source.data_origin.model_dump() == {"x": -3, "y": 5}
    assert source.data_window.model_dump() == {"x": -3, "y": 5, "width": 4, "height": 2}
    assert source.resolved_display_window.model_dump() == data["source"]["display_window"]
    del data["source"]["display_window"]
    source = ImageSpecification.model_validate(data).source
    assert source.resolved_display_window == source.data_window
    del data["source"]["data_origin"]
    source = ImageSpecification.model_validate(data).source
    assert source.data_window.model_dump() == {"x": 0, "y": 0, "width": 4, "height": 2}
    assert source.resolved_display_window == source.data_window
    with pytest.raises(ValidationError):
        Expectations.model_validate(
            {
                "pixels": {
                    "checks": [
                        {"kind": "sample", "position": {"x": -1, "y": 0}, "colour": [0.5], "max_absolute_error": 0}
                    ]
                }
            }
        )


@pytest.mark.parametrize("field", ["data_origin", "display_window"])
@pytest.mark.parametrize("format_name", ["png", "jpeg", "webp", "tiff", "hdr", "dpx"])
def test_explicit_windows_require_exr(field: str, format_name: str) -> None:
    """Even an explicit zero origin is not a portable format control."""
    data = window_specification_data()
    data["source"]["channels"] = ["R", "G", "B"]
    data["source"]["pixels"]["colour"] = [0.5, 0.5, 0.5]
    del data["source"]["data_origin"]
    del data["source"]["display_window"]
    if field == "data_origin":
        data["source"][field] = {"x": 0, "y": 0}
    else:
        data["source"][field] = {"x": 0, "y": 0, "width": 4, "height": 2}
    data["variants"][0]["format"] = format_name
    if format_name == "hdr":
        data["variants"][0]["sample_type"] = "float32"
    else:
        data["variants"][0]["sample_type"] = "uint8"
    with pytest.raises(ValidationError, match="EXR"):
        ImageSpecification.model_validate(data)


@pytest.mark.parametrize("field", ["dimensions", "display_window"])
@pytest.mark.parametrize("dimension", ["width", "height"])
@pytest.mark.parametrize("size", [0, -1])
def test_window_sizes_must_be_positive(field: str, dimension: str, size: int) -> None:
    """Origins may be negative; sizes may not."""
    data = window_specification_data()
    data["source"][field][dimension] = size
    with pytest.raises(ValidationError, match="greater than 0"):
        ImageSpecification.model_validate(data)


@pytest.mark.parametrize("field", ["data_window", "display_window"])
def test_window_alone_is_an_expectation(field: str) -> None:
    """Storage window assertions count as nonempty expectations."""
    window = {"x": -3, "y": 5, "width": 4, "height": 2}
    expected = Expectations.model_validate({field: window})
    assert getattr(expected, field).model_dump() == window


@pytest.mark.parametrize("field", ["data_window", "display_window"])
@pytest.mark.parametrize("dimension", ["width", "height"])
def test_expected_window_size_must_be_positive(field: str, dimension: str) -> None:
    """Storage assertions cannot request an empty window."""
    window = {"x": -3, "y": 5, "width": 4, "height": 2}
    window[dimension] = 0
    with pytest.raises(ValidationError, match="greater than 0"):
        Expectations.model_validate({field: window})
