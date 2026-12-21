"""The one node of the read-only fixture library. It only has to load."""

from __future__ import annotations

from griptape_nodes.exe_types.node_types import DataNode


class ReadOnlyFixtureNode(DataNode):
    def process(self) -> None:
        pass
