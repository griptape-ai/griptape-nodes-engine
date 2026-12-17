"""Input definitions shared by the image fixture tests."""


def window_specification_data() -> dict:
    """Provide data dimensions distinct from the display dimensions."""
    return {
        "id": "windows",
        "source": {
            "dimensions": {"width": 4, "height": 2},
            "data_origin": {"x": -3, "y": 5},
            "display_window": {"x": -5, "y": -2, "width": 12, "height": 10},
            "channels": ["Y"],
            "pixels": {"pattern": "solid", "colour": [0.5]},
        },
        "variants": [{"id": "exr", "format": "exr", "sample_type": "float32"}],
    }
