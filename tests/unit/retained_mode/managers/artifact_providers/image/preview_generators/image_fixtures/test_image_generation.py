"""Procedural inputs have independently specified pixels and storage."""

from pathlib import Path

import pytest
from PIL import Image

from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_generation import (
    read_image,
    write_variant,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    ImageSpecification,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.window_data import (
    window_specification_data,
)


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ({"pattern": "solid", "colour": [1]}, [1, 1, 1, 1]),
        ({"pattern": "gradient", "axis": "x", "start": [0], "end": [1]}, [0, 1 / 3, 2 / 3, 1]),
        ({"pattern": "colour_bars", "axis": "x", "colours": [[0], [1]]}, [0, 0, 1, 1]),
        (
            {"pattern": "checkerboard", "cell_dimensions": {"width": 1, "height": 1}, "colours": [[0], [1]]},
            [0, 1, 0, 1],
        ),
        ({"pattern": "quadrants", "colours": [[0], [1], [0.25], [0.75]]}, [0, 0, 1, 1]),
    ],
)
def test_pattern_pixels(pattern: dict, expected: list[float], tmp_path: Path) -> None:
    """Test pattern pixels."""
    specification = ImageSpecification.model_validate(
        {
            "id": "pattern",
            "source": {"dimensions": {"width": 4, "height": 2}, "channels": ["Y"], "pixels": pattern},
            "variants": [{"id": "png16", "format": "png", "sample_type": "uint16"}],
        }
    )
    path = write_variant(specification, specification.variants[0], tmp_path)
    image = read_image(path)
    pixels = [image.getpixel(x, 0)[0] for x in range(4)]
    assert pixels == pytest.approx(expected, abs=1 / 65535)
    if pattern["pattern"] == "quadrants":
        bottom_left = image.getpixel(0, 1)[0]
        bottom_right = image.getpixel(3, 1)[0]
        assert bottom_left == pytest.approx(0.25, abs=1 / 65535)
        assert bottom_right == pytest.approx(0.75, abs=1 / 65535)


def test_uint16_round_half_up_and_metadata_override(tmp_path: Path) -> None:
    """Test uint16 round half up and metadata override."""
    specification = ImageSpecification.model_validate(
        {
            "id": "metadata",
            "source": {
                "dimensions": {"width": 2, "height": 2},
                "channels": ["R", "G", "B"],
                "metadata": {"gtn_workflow_name": "original"},
                "pixels": {"pattern": "solid", "colour": [0.5, 0.2501, 0.7501]},
            },
            "variants": [
                {
                    "id": "png16",
                    "format": "png",
                    "sample_type": "uint16",
                    "metadata": {"gtn_workflow_name": "test_workflow"},
                    "expect": {"metadata": {"equals": {"gtn_workflow_name": "test_workflow"}}},
                }
            ],
        }
    )
    path = write_variant(specification, specification.variants[0], tmp_path)
    image = read_image(path)
    assert str(image.nativespec().format) == "uint16"
    pixel = image.getpixel(0, 0)[0]
    assert pixel == pytest.approx(32768 / 65535, abs=1e-7)
    assert image.nativespec().get_string_attribute("gtn_workflow_name") == "test_workflow"


def test_one_bit_source_is_stored_as_one_bit(tmp_path: Path) -> None:
    """Test one bit source is stored as one bit."""
    specification = ImageSpecification.model_validate(
        {
            "id": "one_bit",
            "source": {
                "dimensions": {"width": 2, "height": 2},
                "channels": ["Y"],
                "pixels": {"pattern": "solid", "colour": [1]},
            },
            "variants": [{"id": "png1", "format": "png", "sample_type": "uint1"}],
        }
    )
    path = write_variant(specification, specification.variants[0], tmp_path)
    with Image.open(path) as image:
        mode = image.mode
    assert mode == "1"


@pytest.mark.parametrize("explicit_origin", [False, True])
def test_default_windows_roundtrip(tmp_path: Path, *, explicit_origin: bool) -> None:
    """Omitted windows retain the data extent, including an offset origin."""
    data = window_specification_data()
    del data["source"]["display_window"]
    if not explicit_origin:
        del data["source"]["data_origin"]
        origin_x, origin_y = 0, 0
    else:
        origin_x, origin_y = -3, 5
    specification = ImageSpecification.model_validate(data)
    path = write_variant(specification, specification.variants[0], tmp_path)
    native = read_image(path).nativespec()
    assert (native.x, native.y, native.width, native.height) == (origin_x, origin_y, 4, 2)
    assert (native.full_x, native.full_y, native.full_width, native.full_height) == (origin_x, origin_y, 4, 2)


@pytest.mark.parametrize("sample_type", ["float16", "float32"])
@pytest.mark.parametrize("origin", [{"x": -3, "y": 5}, {"x": 3, "y": -5}])
def test_window_roundtrip(sample_type: str, origin: dict, tmp_path: Path) -> None:
    """HALF and FLOAT preserve data and display windows independently."""
    data = window_specification_data()
    data["source"]["data_origin"] = origin
    data["variants"][0]["sample_type"] = sample_type
    data["variants"][0]["expect"] = {
        "dimensions": {"width": 4, "height": 2},
        "data_window": origin | {"width": 4, "height": 2},
        "display_window": data["source"]["display_window"],
        "sample_type": sample_type,
        "pixels": {"checks": [{"kind": "all_pixels", "colour": [0.5], "max_absolute_error": 0}]},
    }
    specification = ImageSpecification.model_validate(data)
    path = write_variant(specification, specification.variants[0], tmp_path)
    image = read_image(path)
    native = image.nativespec()
    assert (native.x, native.y, native.width, native.height) == (origin["x"], origin["y"], 4, 2)
    assert (native.full_x, native.full_y, native.full_width, native.full_height) == (-5, -2, 12, 10)
    assert image.getpixel(origin["x"], origin["y"]) == (0.5,)


@pytest.mark.parametrize(
    ("pattern", "rows"),
    [
        ({"pattern": "solid", "colour": [0.5]}, [[0.5] * 4, [0.5] * 4]),
        ({"pattern": "gradient", "axis": "x", "start": [0], "end": [1]}, [[0, 1 / 3, 2 / 3, 1]] * 2),
        ({"pattern": "gradient", "axis": "y", "start": [0], "end": [1]}, [[0] * 4, [1] * 4]),
        ({"pattern": "colour_bars", "axis": "x", "colours": [[0], [1]]}, [[0, 0, 1, 1]] * 2),
        ({"pattern": "colour_bars", "axis": "y", "colours": [[0], [1]]}, [[0] * 4, [1] * 4]),
        (
            {"pattern": "checkerboard", "cell_dimensions": {"width": 1, "height": 1}, "colours": [[0], [1]]},
            [[0, 1, 0, 1], [1, 0, 1, 0]],
        ),
        ({"pattern": "quadrants", "colours": [[0], [1], [0.25], [0.75]]}, [[0, 0, 1, 1], [0.25, 0.25, 0.75, 0.75]]),
    ],
)
def test_patterns_use_local_coordinates(pattern: dict, rows: list[list[float]], tmp_path: Path) -> None:
    """Every procedural ROI translates into the offset data window."""
    data = window_specification_data()
    data["source"]["pixels"] = pattern
    specification = ImageSpecification.model_validate(data)
    path = write_variant(specification, specification.variants[0], tmp_path)
    image = read_image(path)
    for y, row in enumerate(rows):
        actual = [image.getpixel(x - 3, y + 5)[0] for x in range(4)]
        assert actual == pytest.approx(row, abs=1e-7)
