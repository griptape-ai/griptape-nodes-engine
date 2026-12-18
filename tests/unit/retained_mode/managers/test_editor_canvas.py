"""Keeps the engine's copies of the editor's group drawing rules in step with the editor.

The engine fits groups the way the editor draws them, so it copies the editor's numbers into
`editor_canvas`. This test pins every copied value. The editor (griptape-vsl-gui) has the mirror test,
`src/constants/groupLayout.test.ts`, which pins the same values in
`src/constants/engineGroupLayout.fixture.json` against its own constants.

If this test fails, a value in `editor_canvas.py` changed. Change it back, or change the editor's to
match (see the file each value names) and update both pins: `PINNED` here and the editor's fixture.
"""

from __future__ import annotations

from griptape_nodes.retained_mode.managers import editor_canvas

# The same keys and values as the editor's src/constants/engineGroupLayout.fixture.json.
PINNED = {
    "node_min_width": 600,
    "group_padding_x": 50,
    "group_padding_y": 50,
    "group_header_height": 44,
    "empty_group_width": 400,
    "empty_group_height": 300,
    "group_wall_top": 16,
    "group_wall_bottom": 8,
    "group_wall_row_height": 32,
    "group_wall_inset": 12,
    "group_wall_max_width": 240,
    "group_wall_handle_cell_width": 20,
    "group_wall_handle_gap": 4,
    "group_wall_label_font_size": 14,
    "collapsed_group_width": 400,
    "add_parameter_label": "Add parameter",
    "add_integer_label": "Add Integer",
    "iterative_group_types": ["ForEachGroupNode", "ForLoopGroupNode"],
}


def _engine_values() -> dict[str, object]:
    return {
        "node_min_width": editor_canvas.NODE_CANVAS_MIN_WIDTH,
        "group_padding_x": editor_canvas.GROUP_PADDING_X,
        "group_padding_y": editor_canvas.GROUP_PADDING_Y,
        "group_header_height": editor_canvas.GROUP_HEADER_HEIGHT,
        "empty_group_width": editor_canvas.EMPTY_GROUP_WIDTH,
        "empty_group_height": editor_canvas.EMPTY_GROUP_HEIGHT,
        "group_wall_top": editor_canvas.GROUP_WALL_TOP,
        "group_wall_bottom": editor_canvas.GROUP_WALL_BOTTOM,
        "group_wall_row_height": editor_canvas.GROUP_WALL_ROW_HEIGHT,
        "group_wall_inset": editor_canvas.GROUP_WALL_INSET,
        "group_wall_max_width": editor_canvas.GROUP_WALL_MAX_WIDTH,
        "group_wall_handle_cell_width": editor_canvas.GROUP_WALL_HANDLE_CELL_WIDTH,
        "group_wall_handle_gap": editor_canvas.GROUP_WALL_HANDLE_GAP,
        "group_wall_label_font_size": editor_canvas.GROUP_WALL_LABEL_FONT_SIZE,
        "collapsed_group_width": editor_canvas.COLLAPSED_GROUP_WIDTH,
        "add_parameter_label": editor_canvas.ADD_PARAMETER_LABEL,
        "add_integer_label": editor_canvas.ADD_INTEGER_LABEL,
        "iterative_group_types": sorted(editor_canvas.ITERATIVE_GROUP_TYPES),
    }


def test_copied_editor_values_match_the_pinned_editor_values() -> None:
    """A failure names the value that drifted; see the module docstring for what to change."""
    assert _engine_values() == PINNED
