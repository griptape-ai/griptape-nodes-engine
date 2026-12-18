# Checking the canvas layout

When the agent moves nodes, groups them, or adds notes, it can check how the canvas looks before it tells you it's done. It finds nodes that cover each other and nodes that stick out of their group, then fixes them.

You don't need to do anything to turn this on. The agent checks on its own after it moves nodes itself. It skips the check after just adding nodes, because the engine already placed them. You can also ask it: "check the layout and fix anything that overlaps".

## Where the agent puts new nodes

The engine arranges each node the agent adds right after the agent adds it. New nodes go next to the nodes they connect to. The nodes you placed stay where they are.

When the agent replaces a node, the new one takes the old one's spot. If it's too big to fit there without covering a neighbour, it goes to the nearest free spot instead.

Sometimes the agent adds nodes first and connects them in a later step. The engine places those nodes again once they're connected, so they end up next to the nodes they connect to. If you moved one of them in the meantime, it stays where you put it.

The editor measures a node only after it draws it. Until then, the engine places it by an estimated size. When the agent finishes, the engine places again any node it added that now overlaps something. A measurement that arrives up to 30 seconds after that is handled the same way, unless you've already sent your next message.

The agent re-arranges your whole workflow only when you ask for that, for example "re-arrange the workflow". If you ask it to "clean up" or "tidy", it asks first, or tidies only the nodes it added or the part you named. It never moves your nodes or groups to make room.

The agent makes groups, colors them, or adds notes only when you ask it to. A request like "build an ad workflow" gets plain nodes.

If a node the agent added still overlaps something when it's done, the agent's reply ends with a sentence that names it.

## What the check finds

The check reports three kinds of problems:

- Two boxes overlap. Group boxes and notes count too, so two groups covering each other, or a note on top of a node, are reported. Only boxes at the same level count: two top-level boxes, or two in the same group. A group overlapping its own nodes is expected.
- A node in a group reaches past the edge of the group's box. The report says how far, and on which side.
- A node covers the parameters a subflow or loop group shows down its left or right wall. Those rows hold the group's ports, so its nodes belong beside them.

A node the editor hasn't drawn yet has no measured size. The check estimates its size from its visible parameters, so a problem near such a node may not match the canvas exactly.

## How the agent sees the canvas

Every model gets the check as text, through the `GetCanvasLayoutRequest` tool. It lists each node's box in canvas coordinates and each problem in a sentence.

Models that can read images also get a `view_canvas` tool. It draws a simple picture of the canvas: node boxes with their names, group frames, wires between nodes, and notes in yellow. Nodes with a problem have a red outline. Groups are drawn in their own color.

The picture is drawn by the engine, so it doesn't match the editor's look, and it works without the editor open.

A large canvas is drawn in tiles. The overview labels them like a map (A1, B2, ...) and lists the nodes in each. The agent then looks at one tile, or zooms in on named groups or nodes.

The agent only calls `view_canvas` when it decides to. It never runs on its own.

## Where group positions come from

A node inside a group stores its position relative to the group's top-left corner, the way the editor does. The check adds the group's position, so its boxes are where you see them on the canvas.

When the agent groups nodes, it creates the group together with its nodes and the engine sizes the group around them. Then the engine arranges the new groups so each one moves as a single box. The agent doesn't size groups or place grouped nodes by hand.

The agent can also color a group, with any of the colors in the group's color menu. Ask for it, for example "make the input group green".

## Good to know

- The check only reads the workflow. It never moves anything, so it needs no approval.
- Other MCP clients can call `GetCanvasLayoutRequest` too. Pass `flow_name` to check a flow other than the current one.
- Whether a model can read images comes from the Griptape Cloud model list. For Ollama, LM Studio, and custom endpoints the engine can't tell, so `view_canvas` answers in text and points the agent at `GetCanvasLayoutRequest`.
