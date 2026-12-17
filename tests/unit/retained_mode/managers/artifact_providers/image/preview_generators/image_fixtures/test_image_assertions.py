"""Declarative checks reject independently constructed defects."""

from pathlib import Path

import pytest
from PIL import Image, JpegImagePlugin, PngImagePlugin

try:
    import OpenImageIO as oiio
except ModuleNotFoundError as error:
    if error.name != "OpenImageIO":
        raise
    pytest.skip("OpenImageIO fixture tests require the optional dependency", allow_module_level=True)

from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_assertions import (
    assert_image,
)
from tests.unit.retained_mode.managers.artifact_providers.image.preview_generators.image_fixtures.image_specifications import (
    Expectations,
)


@pytest.mark.parametrize("field", ["dimensions", "sample_type", "channels", "equals", "present", "absent", "pixels"])
def test_checks_accept_expected_and_reject_incorrect_values(field: str, tmp_path: Path) -> None:
    """Test checks accept expected and reject incorrect values."""
    path = tmp_path / "red.png"
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("gtn_workflow_name", "test_workflow")
    with Image.new("RGB", (2, 2), (255, 0, 0)) as image:
        image.save(path, pnginfo=metadata)
    correct = {
        "dimensions": {"width": 2, "height": 2},
        "sample_type": "uint8",
        "channels": ["R", "G", "B"],
        "metadata": {
            "equals": {"gtn_workflow_name": "test_workflow"},
            "present": ["gtn_workflow_name"],
            "absent": ["missing"],
        },
        "pixels": {"checks": [{"kind": "all_pixels", "colour": [1, 0, 0], "max_absolute_error": 0}]},
    }
    assert_image(path, Expectations.model_validate(correct), label="accept")
    if field == "dimensions":
        correct[field]["width"] = 3
    elif field == "sample_type":
        correct[field] = "uint16"
    elif field == "channels":
        correct[field] = ["Y"]
    elif field == "equals":
        correct["metadata"]["equals"]["gtn_workflow_name"] = "wrong"
    elif field == "present":
        correct["metadata"]["present"] = ["another_missing"]
    elif field == "absent":
        correct["metadata"] = {"absent": ["gtn_workflow_name"]}
    else:
        correct[field]["checks"][0]["colour"] = [0, 0, 0]
    with pytest.raises(AssertionError, match="reject"):
        assert_image(path, Expectations.model_validate(correct), label="reject")


@pytest.mark.parametrize("kind", ["all_pixels", "sample", "region"])
def test_pixel_tolerance_and_location(kind: str, tmp_path: Path) -> None:
    """Test pixel tolerance and location."""
    path = tmp_path / "pixel.png"
    with Image.new("RGB", (2, 2), (1, 0, 0)) as image:
        image.save(path)
    check = {"kind": kind, "colour": [0, 0, 0], "max_absolute_error": 1.5 / 255}
    if kind == "sample":
        check["position"] = {"x": 1, "y": 1}
    elif kind == "region":
        check["region"] = {"x": 0, "y": 0, "width": 2, "height": 2}
    assert_image(path, Expectations.model_validate({"pixels": {"checks": [check]}}), label="within")
    check["max_absolute_error"] = 0.5 / 255
    with pytest.raises(AssertionError, match=r"above.*pixel"):
        assert_image(path, Expectations.model_validate({"pixels": {"checks": [check]}}), label="above")


def test_jpeg_encoding_checks(tmp_path: Path) -> None:
    """Test jpeg encoding checks."""
    path = tmp_path / "red.jpg"
    with Image.new("RGB", (8, 8), "red") as image:
        image.save(path, quality=75, subsampling=2)
    expected = Expectations.model_validate({"encoding": {"sampling": 2, "progressive": False}})
    assert_image(path, expected, label="jpeg")
    assert expected.encoding is not None
    expected.encoding.sampling = 0
    with pytest.raises(AssertionError, match=r"jpeg.*sampling"):
        assert_image(path, expected, label="jpeg")


def write_independent_exr(path: Path) -> None:
    """Write without fixture generation so assertion defects cannot cancel out."""
    spec = oiio.ImageSpec(4, 2, 1, oiio.FLOAT)
    spec.x, spec.y = -3, 5
    spec.full_x, spec.full_y = -5, -2
    spec.full_width, spec.full_height = 12, 10
    image = oiio.ImageBuf(spec)
    filled = oiio.ImageBufAlgo.fill(image, (0.25,))
    assert filled
    image.setpixel(-1, 6, (0.75,))
    image.setpixel(0, 6, (0.75,))
    written = image.write(str(path))
    assert written


@pytest.mark.parametrize("field", ["data_window", "display_window"])
@pytest.mark.parametrize("component", ["x", "y", "width", "height"])
def test_independent_window_assertions_reject_mismatch(field: str, component: str, tmp_path: Path) -> None:
    """Native origin and dimensions are checked, not just decoded dimensions."""
    path = tmp_path / "independent.exr"
    write_independent_exr(path)
    values = {
        "data_window": {"x": -3, "y": 5, "width": 4, "height": 2},
        "display_window": {"x": -5, "y": -2, "width": 12, "height": 10},
    }
    expected = Expectations.model_validate(values)
    assert_image(path, expected, label="correct")
    values[field][component] += 1
    expected = Expectations.model_validate(values)
    with pytest.raises(AssertionError, match=field):
        assert_image(path, expected, label="wrong")


@pytest.mark.parametrize("kind", ["sample", "region", "all_pixels"])
def test_independent_pixel_checks_are_local(kind: str, tmp_path: Path) -> None:
    """Selection and diagnostics use local coordinates even at negative origins."""
    path = tmp_path / "independent.exr"
    write_independent_exr(path)
    check = {"kind": kind, "colour": [0.75], "max_absolute_error": 0}
    if kind == "sample":
        check["position"] = {"x": 2, "y": 1}
    elif kind == "region":
        check["region"] = {"x": 2, "y": 1, "width": 2, "height": 1}
    else:
        check["colour"] = [0.25]
    expected = Expectations.model_validate({"pixels": {"checks": [check]}})
    if kind == "all_pixels":
        with pytest.raises(AssertionError, match=r"pixel \(2, 1\)"):
            assert_image(path, expected, label="all")
        return
    assert_image(path, expected, label="selected")
    check["colour"] = [0.5]
    expected = Expectations.model_validate({"pixels": {"checks": [check]}})
    with pytest.raises(AssertionError, match=r"pixel \(2, 1\)"):
        assert_image(path, expected, label="wrong")
    if kind == "sample":
        check["position"]["x"] = 4
    else:
        check["region"]["x"] = 4
    expected = Expectations.model_validate({"pixels": {"checks": [check]}})
    with pytest.raises(AssertionError, match="outside image width"):
        assert_image(path, expected, label="outside")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_actual_pixels_fail(value: float, tmp_path: Path) -> None:
    """Nonfinite pixels must fail even when finite pixels match."""
    path = tmp_path / "nonfinite.tif"
    image = oiio.ImageBuf(oiio.ImageSpec(2, 1, 1, oiio.FLOAT))
    filled = oiio.ImageBufAlgo.fill(image, (0.5,))
    assert filled
    image.setpixel(1, 0, (value,))
    written = image.write(str(path))
    assert written
    expected = Expectations.model_validate(
        {
            "pixels": {
                "checks": [
                    {"kind": "all_pixels", "colour": [0.5], "max_absolute_error": 0},
                ]
            }
        }
    )
    with pytest.raises(AssertionError, match="nonfinite"):
        assert_image(path, expected, label="nonfinite")


@pytest.mark.parametrize("kind", ["sample", "region"])
def test_location_excludes_other_pixels(kind: str, tmp_path: Path) -> None:
    """A spatial check inspects exactly the declared location."""
    path = tmp_path / "spatial.png"
    with Image.new("RGB", (4, 4), "blue") as image:
        image.paste("red", (2, 2, 4, 4))
        image.save(path)
    check = {"kind": kind, "colour": [1, 0, 0], "max_absolute_error": 0}
    location = "position" if kind == "sample" else "region"
    check[location] = {"x": 2, "y": 2}
    if kind == "region":
        check[location].update(width=2, height=2)
    expected = Expectations.model_validate({"pixels": {"checks": [check]}})
    assert_image(path, expected, label="selected")
    check[location]["x"] = 0
    with pytest.raises(AssertionError, match=r"wrong.*pixel"):
        assert_image(path, Expectations.model_validate({"pixels": {"checks": [check]}}), label="wrong")
    check[location]["x"] = 4
    with pytest.raises(AssertionError, match="outside"):
        assert_image(path, Expectations.model_validate({"pixels": {"checks": [check]}}), label="outside")


@pytest.mark.parametrize("field", ["quantization", "progressive"])
def test_jpeg_encoding_rejections(field: str, tmp_path: Path) -> None:
    """Quantization and progressive checks reject differing contracts."""
    path = tmp_path / "red.jpg"
    with Image.new("RGB", (8, 8), "red") as image:
        image.save(path, quality=75)
    with Image.open(path) as image:
        assert isinstance(image, JpegImagePlugin.JpegImageFile)
        tables = image.quantization
    expected = Expectations.model_validate({"encoding": {"quantization": tables, "progressive": False}})
    assert_image(path, expected, label="correct")
    assert expected.encoding is not None
    if field == "quantization":
        assert expected.encoding.quantization is not None
        expected.encoding.quantization[0][0] += 1
    else:
        expected.encoding.progressive = True
    with pytest.raises(AssertionError, match=field):
        assert_image(path, expected, label=field)
