"""How the editor draws nodes and groups, copied here so the engine can size groups the way the editor shows them.

The engine fits a group around its nodes when it changes the group's membership itself (the agent, MCP
and headless callers have no editor to do it). The editor owns these numbers; the engine keeps copies.
Every value below names the editor file it mirrors (paths in griptape-vsl-gui).

Keep the two in step: `tests/unit/retained_mode/managers/test_editor_canvas.py` pins each value, and the
editor has a matching test that pins the same values against its own constants. Changing one here
means changing the editor's to match, and the other way round; both tests name the other side's file.

Spacing the engine chooses for itself (gaps between members it places, size estimates for nodes the
editor has not measured) is not the editor's and lives in `flow_layout`.
"""

from __future__ import annotations

# The least width the editor draws a regular node at, before and after measuring it
# (src/constants/nodeLayout.ts, NODE_MIN_WIDTH).
NODE_CANVAS_MIN_WIDTH = 600.0

# Space a group the editor creates leaves around its members: 50 on the left and right, 50 above and
# below, and a 44 header above the members (src/constants/groupLayout.ts, used by
# src/hooks/useGroupCreation.ts resolveGroupGeometry).
GROUP_PADDING_X = 50.0
GROUP_PADDING_Y = 50.0
GROUP_HEADER_HEIGHT = 44.0
# The box of a group created with nothing selected (src/constants/groupLayout.ts).
EMPTY_GROUP_WIDTH = 400.0
EMPTY_GROUP_HEIGHT = 300.0

# A subflow or loop group draws its own parameters as rows down its left and right walls, under the
# header (src/constants/groupLayout.ts, used by src/components/GroupNode.tsx): rows of 32, starting 16
# below the header and ending 8 above the bottom edge, 12 in from the edge.
GROUP_WALL_TOP = 16.0
GROUP_WALL_BOTTOM = 8.0
GROUP_WALL_ROW_HEIGHT = 32.0
GROUP_WALL_INSET = 12.0
# A wall is at most 240 wide (GroupNode.tsx, the walls' `max-w-[240px]`).
GROUP_WALL_MAX_WIDTH = 240.0
# A row is a 20 wide handle cell, the label, and another 20 wide handle cell, 4 apart
# (src/components/GroupNodeWallParameter.tsx, `w-5` cells in a `gap-1` row). The inner handle is the
# one the members' wires attach to.
GROUP_WALL_HANDLE_CELL_WIDTH = 20.0
GROUP_WALL_HANDLE_GAP = 4.0
GROUP_WALL_HANDLE_CELLS_WIDTH = 2 * GROUP_WALL_HANDLE_CELL_WIDTH + 2 * GROUP_WALL_HANDLE_GAP
# Wall labels are drawn in a 14 px font (GroupNodeWallParameter.tsx, `text-sm`). The engine cannot
# measure text, so it allows GROUP_WALL_LABEL_CHAR_WIDTH per character, rounded up so it is not short.
GROUP_WALL_LABEL_FONT_SIZE = 14.0
GROUP_WALL_LABEL_CHAR_WIDTH = 8.0

# A collapsed group is drawn this wide with only its header and wall rows, whatever its stored size
# (src/constants/groupLayout.ts, used by GroupNode.tsx computeGroupDimensions).
COLLAPSED_GROUP_WIDTH = 400.0

# Labels of the rows the editor adds to a group's walls (src/constants/groupLayout.ts, used by
# GroupNode.tsx renderAddParameter and renderAddIntegerButton).
ADD_PARAMETER_LABEL = "Add parameter"
ADD_INTEGER_LABEL = "Add Integer"
# Loop groups the editor gives the extra "Add Integer" row on the left wall (src/constants/groupLayout.ts).
ITERATIVE_GROUP_TYPES = frozenset({"ForLoopGroupNode", "ForEachGroupNode"})
