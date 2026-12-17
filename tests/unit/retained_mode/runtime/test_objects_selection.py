from griptape_nodes.retained_mode.runtime.objects import WorkflowObjects


def _objects() -> WorkflowObjects:
    objects = WorkflowObjects()
    for name in ("a", "b", "c"):
        objects.add(name, object())
    return objects


class TestSelection:
    def test_replace_keeps_order_and_dedupes(self) -> None:
        objects = _objects()
        objects.replace_selection(["c", "a", "c"])
        assert objects.selection == ["c", "a"]

    def test_add_deselect_toggle(self) -> None:
        objects = _objects()
        objects.replace_selection(["a"])
        objects.add_to_selection(["b", "a"])
        assert objects.selection == ["a", "b"]
        objects.toggle_selection(["a", "c"])
        assert objects.selection == ["b", "c"]
        objects.remove_from_selection(["b"])
        assert objects.selection == ["c"]

    def test_remove_and_rename_follow_selection(self) -> None:
        objects = _objects()
        objects.replace_selection(["a", "b"])
        objects.rename("a", "z")
        assert objects.selection == ["z", "b"]
        objects.remove("z")
        assert objects.selection == ["b"]
