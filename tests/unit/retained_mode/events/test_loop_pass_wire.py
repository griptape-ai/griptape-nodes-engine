"""A loop pass's item is any value a node outputs, so the pass reaches every client whatever it holds."""

import json

import pytest
from griptape.artifacts import ImageUrlArtifact

from griptape_nodes.common.loop_body_scope import LoopPass, LoopPassForNode, LoopPassNodeSnapshot, LoopPassSnapshot
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.base_events import EventResultSuccess
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultSuccess,
    GetLoopPassSnapshotsRequest,
    GetLoopPassSnapshotsResultSuccess,
)


class _NoPlainForm:
    def __str__(self) -> str:
        return "a value with no plain form"


def _result_for_item(item: object) -> EventResultSuccess:
    loop_pass = LoopPassForNode(
        placed_node_name="Save Image",
        passes=(LoopPass(loop_node_name="For Each", index=0, count=2, item=item),),
        body_node_names={"Save Image_1": "Save Image"},
    )
    return EventResultSuccess(
        request=GetLoopPassForNodeRequest(node_name="Save Image_1"),
        result=GetLoopPassForNodeResultSuccess(result_details="ok", loop_pass=loop_pass),
    )


def _sent_item(converter: converters.EventConverter, item: object) -> object:
    result_json = converter.dumps_result(_result_for_item(item))
    assert result_json.error is None
    return json.loads(result_json.text)["result"]["loop_pass"]["passes"][0]["item"]


@pytest.mark.parametrize("converter", [converters.client, converters.engine], ids=["client", "engine"])
class TestLoopPassItemOnTheWire:
    def test_an_image_item_is_sent(self, converter: converters.EventConverter) -> None:
        sent = json.dumps(_sent_item(converter, ImageUrlArtifact("{inputs}/cat.png")))

        assert "{inputs}/cat.png" in sent

    def test_an_item_with_no_plain_form_is_sent_as_its_text(self, converter: converters.EventConverter) -> None:
        assert _sent_item(converter, _NoPlainForm()) == "a value with no plain form"


class TestGetLoopPassForNodeRequest:
    def test_the_pass_is_not_broadcast_by_default(self) -> None:
        assert GetLoopPassForNodeRequest(node_name="Save Image_1").broadcast_result is False


@pytest.mark.parametrize("converter", [converters.client, converters.engine], ids=["client", "engine"])
def test_a_pass_snapshot_is_sent_with_its_values(converter: converters.EventConverter) -> None:
    """A pass snapshot reaches a client with its item and its values."""
    item = ImageUrlArtifact("{inputs}/cat.png")
    snapshot = LoopPassSnapshot(
        loop_pass=LoopPass(loop_node_name="For Each", index=1, count=2, item=item),
        nodes=(
            LoopPassNodeSnapshot(
                placed_node_name="Save Image",
                node_commands={"version": 1, "commands": {}},
                parameter_values={"a1": "{outputs}/cat_1.png"},
                inner_loop_passes=(),
                parameters_left_out=("handle",),
            ),
        ),
    )
    event = EventResultSuccess(
        request=GetLoopPassSnapshotsRequest(node_name="For Each"),
        result=GetLoopPassSnapshotsResultSuccess(result_details="ok", passes=[snapshot]),
    )

    result_json = converter.dumps_result(event)

    assert result_json.error is None
    (sent,) = json.loads(result_json.text)["result"]["passes"]
    assert sent["loop_pass"]["index"] == 1
    assert sent["nodes"][0]["placed_node_name"] == "Save Image"
    assert sent["nodes"][0]["parameter_values"] == {"a1": "{outputs}/cat_1.png"}
    assert sent["nodes"][0]["parameters_left_out"] == ["handle"]
    assert "{inputs}/cat.png" in json.dumps(sent["loop_pass"]["item"])


class TestGetLoopPassSnapshotsRequest:
    def test_the_passes_are_not_broadcast_by_default(self) -> None:
        assert GetLoopPassSnapshotsRequest(node_name="For Each").broadcast_result is False
