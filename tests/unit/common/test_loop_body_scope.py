"""Tests for the scope that names a loop body's copies by the canvas nodes they stand for, and its pass."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from griptape_nodes.common.loop_body_scope import (
    LoopBodyScope,
    LoopPass,
    LoopPassAlreadyRunningError,
    LoopPassForNode,
    LoopPassRegistry,
    current_loop_body_scope,
    entered_loop_body_scope,
    loop_body_scope_for,
)

ENGINE_MADE = {"Start_Package_MultiNode", "End_Multi_Package"}
WORKFLOW_ID = "wf"
COUNT = 3
ITEM = "cat.png"


def _scope(
    node_name_mappings: dict[str, str],
    *,
    loop_pass: LoopPass | None = None,
    enclosing_scope: LoopBodyScope | None = None,
) -> LoopBodyScope:
    return loop_body_scope_for(
        node_name_mappings,
        engine_made_node_names=ENGINE_MADE,
        loop_pass=loop_pass or _loop_pass("ForEach", 0),
        enclosing_scope=enclosing_scope,
    )


def _loop_pass(loop_node_name: str, index: int) -> LoopPass:
    return LoopPass(loop_node_name=loop_node_name, index=index, count=COUNT, item=ITEM)


class TestLoopBodyScopeFor:
    def test_copies_of_a_canvas_loop_stand_for_the_packaged_names(self) -> None:
        scope = _scope({"Body": "Body_1", "Other": "Other_1"})

        assert scope.canvas_name_for("Body_1") == "Body"
        assert scope.canvas_name_for("Other_1") == "Other"
        assert scope.canvas_name_for("Unrelated") is None

    def test_engine_made_copies_stand_for_no_canvas_node(self) -> None:
        scope = _scope({"Start_Package_MultiNode": "S_1", "End_Multi_Package": "E_1", "Body": "Body_1"})

        assert scope.is_engine_node("S_1")
        assert scope.is_engine_node("E_1")
        assert not scope.is_engine_node("Body_1")
        assert scope.canvas_name_for("S_1") is None

    def test_nested_loop_copies_resolve_through_the_enclosing_scope(self) -> None:
        outer = _scope({"Body": "Body_1", "InnerGroup": "InnerGroup_1"})

        # The inner loop packages the outer iteration's copies, so those are its packaged names.
        inner = _scope({"Body_1": "Body_2", "Start_Package_MultiNode": "S_2"}, enclosing_scope=outer)

        assert inner.canvas_name_for("Body_2") == "Body"
        assert inner.is_engine_node("S_2")

    def test_nested_copy_with_no_canvas_node_is_left_out(self) -> None:
        outer = _scope({"Body": "Body_1"})

        inner = _scope({"NotInOuter": "NotInOuter_1"}, enclosing_scope=outer)

        assert inner.canvas_name_for("NotInOuter_1") is None

    def test_a_canvas_loop_records_its_own_pass(self) -> None:
        scope = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 2))

        assert scope.passes == (_loop_pass("ForEach", 2),)

    def test_a_nested_loop_records_the_outer_pass_then_its_own_by_placed_names(self) -> None:
        outer = _scope({"Body": "Body_1", "InnerGroup": "InnerGroup_1"}, loop_pass=_loop_pass("OuterGroup", 1))

        # The inner loop node runs as the outer pass's copy, so its placed name comes from the outer scope.
        inner = _scope({"Body_1": "Body_2"}, loop_pass=_loop_pass("InnerGroup_1", 0), enclosing_scope=outer)

        assert inner.passes == (
            _loop_pass("OuterGroup", 1),
            _loop_pass("InnerGroup", 0),
        )

    def test_each_loop_in_a_nest_keeps_its_own_count_and_item(self) -> None:
        outer = _scope(
            {"Body": "Body_1", "InnerGroup": "InnerGroup_1"},
            loop_pass=LoopPass(loop_node_name="OuterGroup", index=0, count=2, item=200),
        )

        inner = _scope(
            {"Body_1": "Body_2"},
            loop_pass=LoopPass(loop_node_name="InnerGroup_1", index=0, count=3, item=140),
            enclosing_scope=outer,
        )

        assert inner.passes == (
            LoopPass(loop_node_name="OuterGroup", index=0, count=2, item=200),
            LoopPass(loop_node_name="InnerGroup", index=0, count=3, item=140),
        )

    def test_a_while_loop_pass_has_no_count_or_item(self) -> None:
        scope = _scope(
            {"Body": "Body_1"},
            loop_pass=LoopPass(loop_node_name="RetryGroup", index=1, count=None, item=None),
        )

        assert scope.passes == (LoopPass(loop_node_name="RetryGroup", index=1, count=None, item=None),)

    def test_a_pass_over_dict_items_can_key_a_dict(self) -> None:
        first = LoopPass(loop_node_name="ForEach", index=0, count=2, item={"key": "hero", "value": 3})
        second = LoopPass(loop_node_name="ForEach", index=1, count=2, item={"key": "villain", "value": 4})

        records = {first: "hero.png", second: "villain.png"}

        assert records[LoopPass(loop_node_name="ForEach", index=1, count=2, item={"key": "villain", "value": 4})] == (
            "villain.png"
        )

    def test_a_nested_loop_node_the_outer_pass_cannot_trace_keeps_its_own_name(self) -> None:
        outer = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("OuterGroup", 0))

        inner = _scope({"Body_1": "Body_2"}, loop_pass=_loop_pass("Untraced", 0), enclosing_scope=outer)

        assert inner.passes[-1] == _loop_pass("Untraced", 0)


class TestLoopBodyScopeLoopPassFor:
    def test_a_placed_copy_reports_its_placed_node_pass_and_body(self) -> None:
        scope = _scope(
            {"Body": "Body_1", "Other": "Other_1", "Start_Package_MultiNode": "S_1"},
            loop_pass=_loop_pass("ForEach", 1),
        )

        assert scope.loop_pass_for("Body_1") == LoopPassForNode(
            placed_node_name="Body",
            passes=(_loop_pass("ForEach", 1),),
            body_node_names={"Body_1": "Body", "Other_1": "Other"},
        )

    def test_an_engine_made_copy_or_unknown_name_has_no_pass(self) -> None:
        scope = _scope({"Body": "Body_1", "Start_Package_MultiNode": "S_1"})

        assert scope.loop_pass_for("S_1") is None
        assert scope.loop_pass_for("Unrelated") is None


class TestLoopPassRegistry:
    def test_a_registered_copy_reports_its_pass_until_removed(self) -> None:
        registry = LoopPassRegistry()
        scope = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 1))

        registry.add_pass(WORKFLOW_ID, scope)
        found = registry.loop_pass_for(WORKFLOW_ID, "Body_1")
        registry.remove_pass(WORKFLOW_ID, scope)

        assert found is not None
        assert found.placed_node_name == "Body"
        assert found.passes == (_loop_pass("ForEach", 1),)
        assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is None

    def test_a_copy_in_another_workflow_is_not_found(self) -> None:
        registry = LoopPassRegistry()
        registry.add_pass(WORKFLOW_ID, _scope({"Body": "Body_1"}))

        assert registry.loop_pass_for("other workflow", "Body_1") is None

    def test_a_copy_already_running_fails_the_pass_and_registers_none_of_it(self) -> None:
        registry = LoopPassRegistry()
        running = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 0))
        registry.add_pass(WORKFLOW_ID, running)
        clashing = _scope({"Other": "Other_1", "Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 1))

        with pytest.raises(LoopPassAlreadyRunningError) as raised:
            registry.add_pass(WORKFLOW_ID, clashing)

        assert str(raised.value) == (
            "Attempted to run pass 2 of 'ForEach'. Failed because node 'Body_1' is already running in another pass."
        )
        assert registry.loop_pass_for(WORKFLOW_ID, "Other_1") is None
        found = registry.loop_pass_for(WORKFLOW_ID, "Body_1")
        assert found is not None
        assert found.passes[-1].index == 0

    def test_removing_a_pass_leaves_copies_another_pass_registered(self) -> None:
        registry = LoopPassRegistry()
        first = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 0))
        registry.add_pass(WORKFLOW_ID, first)
        registry.remove_pass(WORKFLOW_ID, first)
        second = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 1))
        registry.add_pass(WORKFLOW_ID, second)

        registry.remove_pass(WORKFLOW_ID, first)

        found = registry.loop_pass_for(WORKFLOW_ID, "Body_1")
        assert found is not None
        assert found.passes[-1].index == 1


class TestEnteredLoopBodyScope:
    def test_scope_is_set_and_registered_inside_and_removed_after(self) -> None:
        registry = LoopPassRegistry()
        scope = _scope({"Body": "Body_1"})

        with entered_loop_body_scope(scope, registry=registry, workflow_id=WORKFLOW_ID):
            assert current_loop_body_scope.get() is scope
            assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is not None

        assert current_loop_body_scope.get() is None
        assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is None

    def test_scope_is_reset_and_removed_when_the_block_raises(self) -> None:
        registry = LoopPassRegistry()
        scope = _scope({"Body": "Body_1"})

        def fail_inside_the_scope() -> None:
            with entered_loop_body_scope(scope, registry=registry, workflow_id=WORKFLOW_ID):
                msg = "iteration failed"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError):
            fail_inside_the_scope()

        assert current_loop_body_scope.get() is None
        assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is None

    @pytest.mark.asyncio
    async def test_scope_is_removed_when_the_pass_is_cancelled(self) -> None:
        registry = LoopPassRegistry()
        scope = _scope({"Body": "Body_1"})
        entered = asyncio.Event()

        async def run_pass() -> None:
            with entered_loop_body_scope(scope, registry=registry, workflow_id=WORKFLOW_ID):
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.ensure_future(run_pass())
        await entered.wait()
        assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert registry.loop_pass_for(WORKFLOW_ID, "Body_1") is None

    def test_a_copy_already_running_fails_before_the_scope_is_set(self) -> None:
        registry = LoopPassRegistry()
        running = _scope({"Body": "Body_1"})
        registry.add_pass(WORKFLOW_ID, running)

        with (
            pytest.raises(LoopPassAlreadyRunningError),
            entered_loop_body_scope(
                _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 1)),
                registry=registry,
                workflow_id=WORKFLOW_ID,
            ),
        ):
            pass

        assert current_loop_body_scope.get() is None
        found = registry.loop_pass_for(WORKFLOW_ID, "Body_1")
        assert found is not None
        assert found.passes[-1].index == 0, "the failed pass removed the running pass's copy"

    def test_a_thread_the_pass_starts_finds_the_pass_through_the_registry(self) -> None:
        registry = LoopPassRegistry()
        scope = _scope({"Body": "Body_1"}, loop_pass=_loop_pass("ForEach", 2))

        with (
            entered_loop_body_scope(scope, registry=registry, workflow_id=WORKFLOW_ID),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            seen_on_thread = pool.submit(
                lambda: (current_loop_body_scope.get(), registry.loop_pass_for(WORKFLOW_ID, "Body_1"))
            ).result()

        context_scope, found = seen_on_thread
        assert context_scope is None, "a pool thread should not see the ContextVar; the test would prove nothing"
        assert found is not None
        assert found.passes == (_loop_pass("ForEach", 2),)

    @pytest.mark.asyncio
    async def test_tasks_started_inside_see_the_scope_and_their_own_does_not_leak_out(self) -> None:
        registry = LoopPassRegistry()
        outer = _scope({"Body": "Body_1"})
        inner = _scope({"Other": "Other_1"})
        seen_in_task = []

        async def iteration() -> None:
            seen_in_task.append(current_loop_body_scope.get())
            with entered_loop_body_scope(inner, registry=registry, workflow_id=WORKFLOW_ID):
                await asyncio.sleep(0)

        with entered_loop_body_scope(outer, registry=registry, workflow_id=WORKFLOW_ID):
            await asyncio.ensure_future(iteration())
            assert current_loop_body_scope.get() is outer

        assert seen_in_task == [outer]
