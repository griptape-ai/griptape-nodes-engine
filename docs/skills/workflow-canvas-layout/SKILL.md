---
name: workflow-canvas-layout
description: Place, move, resize, and arrange nodes on a Griptape Nodes canvas so a flow reads clearly. Use when creating nodes that connect to existing ones, when asked to tidy, lay out, move, resize, or respace nodes, or when a built flow has overlapping nodes.
---

# Workflow Canvas Layout

This skill covers where nodes go on the canvas and how big they are. Every node keeps both in its metadata, and agents read and write them with the node metadata requests.

## How position and size work

- **Position** is `metadata["position"] = {"x": ..., "y": ...}`, the node's top-left corner on the canvas. A node created without one sits at (0, 0), on top of any other node there.
- **Size** is `metadata["size"] = {"width": ..., "height": ...}`.
    - It is missing until a node type sets it or the editor measures the node, so a node you just created may have none.
    - The editor draws an expanded node at least 600 wide. A smaller stored width is shown as 600.
    - A collapsed node is 300 by 48.
- **Read** them with `GetNodeMetadataRequest(node_name)`. `GetFlowSummaryRequest` lists every node's position and size in one call.
- **Write** them with `SetNodeMetadataRequest(node_name, metadata={...})`, or wrap several of them in one `EventRequestBatch` call to change many nodes at once. A key you pass replaces its whole value, so always send both `x` and `y`, and both `width` and `height`. A size with only a height drops the width.
- The editor moves or resizes the node on the canvas as soon as the request succeeds.

## Place a new node when you create it

Pass `metadata={"position": {...}}` on `CreateNodeRequest`. Do not create a node and move it afterward.

1. Read the position and size of the node that feeds the new one, from the flow summary or `GetNodeMetadataRequest`.
1. Put the new node in the next column to the right: `x = source.x + source.width + 200`, `y = source.y`.
1. When several new nodes feed the same node, stack them in one column. Each goes below the last at `y = previous.y + previous.height + 100`.
1. A node that nothing feeds goes in the leftmost column below the nodes already there, or at (0, 0) in an empty flow.
1. A node with no stored size is 600 wide. Its height is unknown, so assume about 400 and leave room.

Nodes created in the same batch are not in the flow yet, so work out their positions from the plan before you send it.

## Arrange an existing canvas

Use these steps to tidy or respace a flow that already has nodes.

1. **Read the graph.** Get every node's position and size and every connection (`ListConnectionsForNodeRequest`, or the flow summary). Work out which nodes feed which.
1. **Group into columns.** A node's column is its depth in the flow, with sources on the left. Nodes that feed the same stage share a column.
1. **Align and space.** Give each column one shared left edge. Use the same gap between columns, about 200 px edge to edge. Compute each column's x from the widest node in the previous column plus the gap.
1. **Place side branches.** A node that feeds a column from outside the main row goes above or below that column, aligned to its left edge, close enough that its wire is short.
1. **Keep wires short and uncrossed.** Order the nodes in a column so wires run left to right. If a wire must loop back, move its source closer to its target.
1. **Anchor notes.** A note that describes a node goes directly above it, with the same left edge and width, and a gap of 50 to 110 px. Moving a node does not move its note, so move each note too.
1. **Apply in one batch.** Send all the position and size changes as `SetNodeMetadataRequest` entries in one `EventRequestBatch` call.
1. **Verify and show.** Read the positions back, check the alignments and gaps, and fix any misses. Then frame only the nodes you moved with `FrameNodesRequest(node_names=[...], mode="fit")`.

## Rules

- **Do not run `AutoLayoutFlowRequest` on a canvas the user has arranged.** It moves every node and note, which breaks groupings the user made.
- **`AutoLayoutFlowRequest` ignores node sizes.** It places columns 650 px apart and rows 300 px apart. Nodes wider than 600 or taller than 300 can overlap. On a canvas that needs a full layout, compute positions from the real sizes instead.
- **Ask when it is a matter of taste.** If the choice is where a branch sits or whether a wire runs diagonally, describe the options and ask before moving anything.
- **Sizes are estimates until you read them back.** The engine stores the size it was given. It does not know what the editor drew.
- **Frame at the end, and only what you moved.** Do not frame the whole canvas.
