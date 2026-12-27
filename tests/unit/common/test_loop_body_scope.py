"""Tests for the scope that names a loop body's copies by the canvas nodes they stand for."""

import asyncio

import pytest

from griptape_nodes.common.loop_body_scope import (
    LoopPass,
    LoopPassSnapshot,
    LoopPassSnapshots,
    current_loop_body_scope,
    entered_loop_body_scope,
    loop_body_scope_for,
)

ENGINE_MADE = {"Start_Package_MultiNode", "End_Multi_Package"}


class TestLoopBodyScopeFor:
    def test_copies_of_a_canvas_loop_stand_for_the_packaged_names(self) -> None:
        scope = loop_body_scope_for(
            {"Body": "Body_1", "Other": "Other_1"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=None,
        )

        assert scope.canvas_name_for("Body_1") == "Body"
        assert scope.canvas_name_for("Other_1") == "Other"
        assert scope.canvas_name_for("Unrelated") is None

    def test_engine_made_copies_stand_for_no_canvas_node(self) -> None:
        scope = loop_body_scope_for(
            {"Start_Package_MultiNode": "S_1", "End_Multi_Package": "E_1", "Body": "Body_1"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=None,
        )

        assert scope.is_engine_node("S_1")
        assert scope.is_engine_node("E_1")
        assert not scope.is_engine_node("Body_1")
        assert scope.canvas_name_for("S_1") is None

    def test_nested_loop_copies_resolve_through_the_enclosing_scope(self) -> None:
        outer = loop_body_scope_for(
            {"Body": "Body_1", "InnerGroup": "InnerGroup_1"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=None,
        )

        # The inner loop packages the outer iteration's copies, so those are its packaged names.
        inner = loop_body_scope_for(
            {"Body_1": "Body_2", "Start_Package_MultiNode": "S_2"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=outer,
        )

        assert inner.canvas_name_for("Body_2") == "Body"
        assert inner.is_engine_node("S_2")

    def test_nested_copy_with_no_canvas_node_is_left_out(self) -> None:
        outer = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)

        inner = loop_body_scope_for(
            {"NotInOuter": "NotInOuter_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=outer
        )

        assert inner.canvas_name_for("NotInOuter_1") is None

    def test_each_copy_names_the_node_it_was_copied_from(self) -> None:
        scope = loop_body_scope_for(
            {"Start_Package_MultiNode": "S_1", "Body": "Body_1"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=None,
        )

        assert scope.copied_from == {"Body_1": "Body"}

    def test_a_nested_copy_names_the_enclosing_pass_copy_it_was_copied_from(self) -> None:
        outer = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)

        inner = loop_body_scope_for(
            {"Body_1": "Body_2", "NotInOuter": "NotInOuter_2"},
            engine_made_node_names=ENGINE_MADE,
            enclosing_scope=outer,
        )

        # Unlike its canvas name, the node a copy was copied from is known even when it traces to no canvas node.
        assert inner.copied_from == {"Body_2": "Body_1", "NotInOuter_2": "NotInOuter"}


class TestEnteredLoopBodyScope:
    def test_scope_is_set_inside_and_reset_after(self) -> None:
        scope = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)

        with entered_loop_body_scope(scope):
            assert current_loop_body_scope.get() is scope

        assert current_loop_body_scope.get() is None

    def test_scope_is_reset_when_the_block_raises(self) -> None:
        scope = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)

        def fail_inside_the_scope() -> None:
            with entered_loop_body_scope(scope):
                msg = "iteration failed"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError):
            fail_inside_the_scope()

        assert current_loop_body_scope.get() is None

    @pytest.mark.asyncio
    async def test_tasks_started_inside_see_the_scope_and_their_own_does_not_leak_out(self) -> None:
        outer = loop_body_scope_for({"Body": "Body_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)
        inner = loop_body_scope_for({"Other": "Other_1"}, engine_made_node_names=ENGINE_MADE, enclosing_scope=None)
        seen_in_task = []

        async def iteration() -> None:
            seen_in_task.append(current_loop_body_scope.get())
            with entered_loop_body_scope(inner):
                await asyncio.sleep(0)

        with entered_loop_body_scope(outer):
            await asyncio.ensure_future(iteration())
            assert current_loop_body_scope.get() is outer

        assert seen_in_task == [outer]


class TestLoopPass:
    def test_a_pass_over_dict_items_can_key_a_dict(self) -> None:
        first = LoopPass(loop_node_name="ForEach", index=0, count=2, item={"key": "hero", "value": 3})
        second = LoopPass(loop_node_name="ForEach", index=1, count=2, item={"key": "villain", "value": 4})

        records = {first: "hero.png", second: "villain.png"}

        assert records[LoopPass(loop_node_name="ForEach", index=1, count=2, item={"key": "villain", "value": 4})] == (
            "villain.png"
        )


def _snapshot(index: int) -> LoopPassSnapshot:
    return LoopPassSnapshot(loop_pass=LoopPass(loop_node_name="ForEach", index=index, count=3, item=index), nodes=())


class TestLoopPassSnapshots:
    def test_passes_come_back_in_pass_order_whatever_order_they_ended_in(self) -> None:
        snapshots = LoopPassSnapshots()
        snapshots.start_run()

        for index in (2, 0, 1):
            snapshots.keep(_snapshot(index))

        assert snapshots.passes() == [_snapshot(0), _snapshot(1), _snapshot(2)]

    def test_starting_a_run_forgets_the_last_runs_passes(self) -> None:
        snapshots = LoopPassSnapshots()
        snapshots.keep(_snapshot(0))

        snapshots.start_run()

        assert snapshots.passes() == []

    def test_a_parameter_left_out_is_first_once_per_run(self) -> None:
        snapshots = LoopPassSnapshots()
        snapshots.start_run()
        assert snapshots.first_left_out_this_run("Body", "handle")
        assert not snapshots.first_left_out_this_run("Body", "handle")
        assert snapshots.first_left_out_this_run("Body", "other")
        assert snapshots.first_left_out_this_run("Other", "handle")
        snapshots.start_run()
        assert snapshots.first_left_out_this_run("Body", "handle")

    def test_a_run_in_another_process_has_no_passes_until_the_next_run(self) -> None:
        snapshots = LoopPassSnapshots()
        snapshots.keep(_snapshot(0))

        snapshots.mark_ran_in_another_process()
        assert snapshots.passes() is None

        snapshots.start_run()
        assert snapshots.passes() == []
