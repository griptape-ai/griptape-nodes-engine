"""A loop pass's item is any value a node outputs, so the pass reaches every client whatever it holds."""

import json

import pytest
from griptape.artifacts import ImageUrlArtifact

from griptape_nodes.common.loop_body_scope import LoopPass, LoopPassForNode
from griptape_nodes.retained_mode.events import converters
from griptape_nodes.retained_mode.events.base_events import EventResultSuccess
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultSuccess,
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
