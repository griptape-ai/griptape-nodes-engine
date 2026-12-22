"""Unit tests for `ModelAccessComponent`.

Focused on:
- __init__ decorates an already-added parameter (Options + Button traits,
  ui_options data + row icons + subtitles) without touching its identity
  (name / type / input_types / tooltip / declarative default_value)
- __init__ moves the parameter's stored value off a denied default when a
  permitted alternative exists; declarative default_value is left alone
- constructor preconditions: parameter must be attached to node, must not
  already carry Options / Button
- on_value_changed() sets and clears the badge from the cached denial map
- refresh() re-queries the engine and rebuilds decoration + badge
- query_for_denial() returns a live verdict; falls through to None on failure
- raise_if_denied() raises RuntimeError with the denial reason
- pick_permitted_default() prefers the node's DEFAULT_MODEL, falls back to
  the first allowed choice, and returns None when every declared choice is denied
- SuccessFailure-style usage: node calls query_for_denial and routes into
  _set_status_results (validated indirectly -- the component itself never
  raises, so the node's failure branch stays reachable)
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from griptape_nodes.exe_types.core_types import Parameter
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.exe_types.param_components.model_access_component import ModelAccessComponent
from griptape_nodes.retained_mode.engine import current_engine

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeResultFailure
from griptape_nodes.traits.button import Button
from griptape_nodes.traits.options import Options

_LIBRARY_NAME = "model-access-param-test-library"


class _AccessProbeNode(BaseNode):
    """Concrete BaseNode used to exercise ModelAccessComponent."""

    def __init__(self, name: str, metadata=None) -> None:  # noqa: ANN001
        super().__init__(name=name, metadata=metadata)


@pytest.fixture(autouse=True)
def _clean_registry():  # noqa: ANN202
    """Clear the LibraryRegistry singletons before and after each test."""
    from griptape_nodes.node_library.library_registry import LibraryRegistry

    stores = ("_libraries", "_node_aliases", "_collision_node_names_to_library_names", "_registered_widgets")
    for store in stores:
        getattr(LibraryRegistry, store).clear()
    yield
    for store in stores:
        getattr(LibraryRegistry, store).clear()


def _register_probe_node(*, node_declarations=(), library_declarations=()) -> None:  # noqa: ANN001
    """Register _AccessProbeNode in a test library so QueryModelAccessForNode resolves it."""
    from griptape_nodes.node_library.library_registry import (
        LibraryMetadata,
        LibraryRegistry,
        LibrarySchema,
        NodeMetadata,
    )

    schema = LibrarySchema(
        name=_LIBRARY_NAME,
        library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
        metadata=LibraryMetadata(
            author="t",
            description="d",
            library_version="1.0.0",
            engine_version="1.0.0",
            tags=[],
            declarations=list(library_declarations),
        ),
        categories=[],
        nodes=[],
    )
    library = LibraryRegistry.generate_new_library(library_data=schema)
    library.register_new_node_type(
        _AccessProbeNode,
        NodeMetadata(category="t", description="d", display_name="Probe", declarations=list(node_declarations)),
    )


def _catalog():  # noqa: ANN202
    from griptape_nodes.node_library.library_declarations import (
        KeySupport,
        Model,
        ModelCatalogLibraryProperty,
        ModelProvider,
    )

    return ModelCatalogLibraryProperty(
        providers={
            "provider": ModelProvider(
                display_name="Provider",
                models={
                    "gtc_test_alpha": Model(
                        display_name="Alpha",
                        family="TestFam",
                        provider_model_id="alpha",
                        key_support=KeySupport.REQUIRES_GRIPTAPE_KEY,
                    ),
                    "gtc_test_beta": Model(
                        display_name="Beta",
                        family="TestFam",
                        provider_model_id="beta",
                        key_support=KeySupport.REQUIRES_GRIPTAPE_KEY,
                    ),
                    # Mirrors the real shape a readable name hides: a vendor prefix
                    # and a build date the display name drops.
                    "gtc_test_dated": Model(
                        display_name="Dated Pro",
                        family="TestFam",
                        provider_model_id="vendor-dated-pro-260101",
                        key_support=KeySupport.REQUIRES_GRIPTAPE_KEY,
                    ),
                },
            ),
        }
    )


def _build_probe_node_with_component(  # noqa: PLR0913
    *,
    model_choices: list[str],
    default_model: str,
    initial_stored_value: str | None = None,
    deprecated_values: dict[str, str] | None = None,
    keep_unlisted_values: bool = False,
    allow_custom_values: bool = False,
) -> tuple[_AccessProbeNode, ModelAccessComponent, Parameter]:
    """Build node + parameter + component (fully installed) and return all three.

    Under the new one-step construction API, the component installs its
    ``Options`` + ``Button`` traits and applies the initial badge inside
    ``__init__``. There is no observable "pre-install" state.

    ``initial_stored_value``: if set, the parameter's stored value is set to
    this via ``set_parameter_value(initial_setup=True)`` BEFORE the component
    is constructed, so the constructor sees it as the current value. Use this
    to test the "born with a denied value" path, or a legacy value awaiting
    migration.
    """
    from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty

    _register_probe_node(
        node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_test_alpha", "gtc_test_beta", "gtc_test_dated"])],
        library_declarations=[_catalog()],
    )

    node = _AccessProbeNode(name="probe")
    param = Parameter(
        name="model",
        type="str",
        default_value=default_model,
        tooltip="Choose a model",
        ui_options={"display_name": "prompt model"},
    )
    node.add_parameter(param)
    if initial_stored_value is not None:
        node.set_parameter_value(param.name, initial_stored_value, initial_setup=True)
    component = ModelAccessComponent(
        node=node,
        parameter=param,
        model_choices=model_choices,
        default_model=default_model,
        deprecated_values=deprecated_values,
        keep_unlisted_values=keep_unlisted_values,
        allow_custom_values=allow_custom_values,
    )
    return node, component, param


def _install_probe_node_with_helper(
    *,
    model_choices: list[str],
    default_model: str,
) -> tuple[_AccessProbeNode, ModelAccessComponent]:
    """Legacy tuple-of-2 shim over _build_probe_node_with_component for tests that don't want the Parameter object."""
    node, helper, _param = _build_probe_node_with_component(
        model_choices=model_choices,
        default_model=default_model,
    )
    return node, helper


class TestPickPermittedDefault:
    def test_prefers_default_when_allowed(self) -> None:
        _, helper = _install_probe_node_with_helper(
            model_choices=["alpha", "beta"],
            default_model="alpha",
        )
        assert helper.pick_permitted_default() == "alpha"

    def test_falls_back_to_first_allowed_when_default_denied(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(
                model_choices=["alpha", "beta"],
                default_model="alpha",
            )
            # Alpha is denied at construction time; beta is the fallback.
            assert helper.pick_permitted_default() == "beta"
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_returns_none_when_every_choice_is_denied(self, engine: Engine) -> None:
        """Every declared choice denied -> None. Caller decides what to do next.

        The helper does not silently return a denied model as the default -- that
        would hide the failure mode. Callers typically wire this as
        ``pick_permitted_default() or DEFAULT_MODEL`` so the parameter still has
        a bindable value and the badge renders against it.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_all(_checkpoint: object) -> CheckpointDenial:
            return CheckpointDenial(failures=(CheckpointFailure(detail="Nothing enabled."),))

        engine.event_manager.add_authorization_hook(deny_all)
        try:
            _, helper = _install_probe_node_with_helper(
                model_choices=["alpha", "beta"],
                default_model="alpha",
            )
            assert helper.pick_permitted_default() is None
        finally:
            engine.event_manager.remove_authorization_hook(deny_all)


class TestInstall:
    def test_install_adds_button_trait_alongside_options(self) -> None:
        node, _helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        param = node.get_parameter_by_name("model")
        assert param is not None
        assert len(param.find_elements_by_type(Options)) == 1
        assert len(param.find_elements_by_type(Button)) == 1

    def test_install_populates_ui_options_with_dropdown_data(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, _helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")

            param = node.get_parameter_by_name("model")
            assert param is not None
            ui = param.ui_options
            assert ui["dropdown_row_icons"] is True
            assert ui["dropdown_row_subtitles"] is True
            # Both rows keep the provider id as `name` and gain the catalog name as `label`.
            # Alpha carries the denial decoration; neither id earns a subtitle, since
            # "Alpha"/"Beta" spell their ids.
            data_by_name = {row["name"]: row for row in ui["data"]}
            assert data_by_name["alpha"]["label"] == "Alpha"
            assert data_by_name["alpha"]["icon"] == "shield-off"
            assert data_by_name["alpha"]["subtitle"] == "Not permitted by your license"
            assert data_by_name["beta"]["label"] == "Beta"
            assert "icon" not in data_by_name["beta"]
            assert "subtitle" not in data_by_name["beta"]
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_id_is_shown_as_a_subtitle_only_when_the_label_drops_detail(self) -> None:
        """A dated id earns a second line; an id its label already spells does not.

        Two thirds of the real catalog names a model the way its id spells it
        ("GPT-5.5" / ``gpt-5.5``), and ``o3``'s display name IS ``o3``, so an
        unconditional subtitle would double every such row's height to repeat the
        text above it.
        """
        node, _helper = _install_probe_node_with_helper(
            model_choices=["beta", "vendor-dated-pro-260101"],
            default_model="beta",
        )

        param = node.get_parameter_by_name("model")
        assert param is not None
        data_by_name = {row["name"]: row for row in param.ui_options["data"]}
        # "Dated Pro" drops the prefix and the build date, so the id is worth showing.
        assert data_by_name["vendor-dated-pro-260101"]["label"] == "Dated Pro"
        assert data_by_name["vendor-dated-pro-260101"]["subtitle"] == "vendor-dated-pro-260101"
        # "Beta" differs from `beta` only in case.
        assert "subtitle" not in data_by_name["beta"]

    def test_denial_subtitle_outranks_the_id_subtitle(self, engine) -> None:  # noqa: ANN001
        """A gated row says why it is gated, even when its id would earn a subtitle.

        The two subtitle writers meet only here: a dated id claims the subtitle,
        and a denial then replaces it. Writing them in the other order would leave
        a gated row showing its build id where the reason should be, and the artist
        would see no explanation for a model they cannot use.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_dated(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_dated":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Dated Pro not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_dated)
        try:
            node, _helper = _install_probe_node_with_helper(
                model_choices=["beta", "vendor-dated-pro-260101"],
                default_model="beta",
            )

            param = node.get_parameter_by_name("model")
            assert param is not None
            data_by_name = {row["name"]: row for row in param.ui_options["data"]}
            dated = data_by_name["vendor-dated-pro-260101"]
            assert dated["label"] == "Dated Pro"
            assert dated["icon"] == "shield-off"
            assert dated["subtitle"] == "Not permitted by your license"
        finally:
            engine.event_manager.remove_authorization_hook(deny_dated)

    def test_choice_the_catalog_does_not_describe_carries_no_label(self) -> None:
        """An undeclared choice renders as its own id rather than an invented name.

        The component does not synthesize a label, and it omits the id subtitle
        too: with no label the id is already the row's visible text, so repeating
        it would print the same string twice.
        """
        node, _helper = _install_probe_node_with_helper(
            model_choices=["alpha", "gamma"],
            default_model="alpha",
        )

        param = node.get_parameter_by_name("model")
        assert param is not None
        data_by_name = {row["name"]: row for row in param.ui_options["data"]}
        assert data_by_name["gamma"] == {"name": "gamma"}

    def test_install_preserves_parameter_identity(self) -> None:
        """Install must not change parameter name / type / tooltip / stored value."""
        node, _helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        pre_param = node.get_parameter_by_name("model")
        assert pre_param is not None
        pre_name, pre_type, pre_tooltip = pre_param.name, pre_param.type, pre_param.tooltip
        pre_display_name = pre_param.ui_options.get("display_name")

        post_param = node.get_parameter_by_name("model")
        assert post_param is not None
        assert post_param.name == pre_name
        assert post_param.type == pre_type
        assert post_param.tooltip == pre_tooltip
        # update_ui_options merges; display_name set by the node must survive.
        assert post_param.ui_options.get("display_name") == pre_display_name

    def test_install_applies_initial_badge_when_stored_value_denied(self, engine: Engine) -> None:
        """A node born with a denied stored value shows the badge immediately.

        Setup: every choice is denied so ``pick_permitted_default()`` returns
        None and the constructor cannot relocate the stored value to a
        permitted alternative. The badge therefore fires against the
        original stored value.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_everything(_checkpoint: object) -> CheckpointDenial:
            return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))

        engine.event_manager.add_authorization_hook(deny_everything)
        try:
            _node, _component, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="alpha",
                initial_stored_value="alpha",
            )

            badge = param.get_badge()
            assert badge is not None
            assert "not permitted" in badge.message.lower()
            assert "Alpha not enabled." in badge.message
        finally:
            engine.event_manager.remove_authorization_hook(deny_everything)

    def test_constructor_relocates_stored_value_off_denied_default(self, engine: Engine) -> None:
        """Constructor moves the stored value off a denied default to a permitted alternative.

        The parameter's declarative default_value is preserved (unchanged); only
        the stored value is relocated. This is how a legacy workflow that saved
        a since-denied model gets an initial usable selection when it reloads.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha denied."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, _component, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="alpha"
            )

            # Stored value moved to permitted 'beta'.
            assert node.get_parameter_value("model") == "beta"
            # No badge -- the current stored value is permitted.
            assert param.get_badge() is None
            # Declarative default_value on the Parameter is untouched.
            assert param.default_value == "alpha"
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestConstructorPreconditions:
    """The component's constructor rejects misuse rather than silently misbehaving.

    Under the one-step API, ``install()`` is folded into ``__init__``. The
    parameter-shape checks (parameter-not-attached, pre-existing Options trait,
    pre-existing Button trait, second-instance-on-same-parameter) all fire from
    the constructor. The checks on the declared choice list live in
    ``TestDeprecatedValuesValidation``.
    """

    def test_raises_when_parameter_is_not_on_node(self) -> None:
        """Parameter must be attached to the node (via add_parameter) before component construction."""
        _register_probe_node()
        node = _AccessProbeNode(name="probe")
        orphan = Parameter(name="model", type="str", default_value="alpha", tooltip="")
        # Note: no node.add_parameter(orphan) call.

        with pytest.raises(ValueError, match="not attached to node"):
            ModelAccessComponent(node=node, parameter=orphan, model_choices=["alpha"], default_model="alpha")

    def test_raises_when_second_component_attaches_to_same_parameter(self) -> None:
        """Constructing a second component against the same parameter raises.

        The first component adds an Options trait, so the second construction
        trips the pre-existing-Options precondition — same error, same reason
        as if the caller had attached Options themselves before construction.
        """
        _node, _first_component, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="alpha"
        )

        with pytest.raises(ValueError, match="already carries an Options trait"):
            ModelAccessComponent(node=_node, parameter=param, model_choices=["alpha", "beta"], default_model="alpha")

    def test_raises_when_parameter_already_has_options(self) -> None:
        """A Parameter constructed with traits={Options(...)} would end up with two Options."""
        _register_probe_node()
        node = _AccessProbeNode(name="probe")

        param = Parameter(
            name="model",
            type="str",
            default_value="alpha",
            tooltip="",
            traits={Options(choices=["alpha"])},
        )
        node.add_parameter(param)

        with pytest.raises(ValueError, match="already carries an Options trait"):
            ModelAccessComponent(node=node, parameter=param, model_choices=["alpha"], default_model="alpha")

    def test_raises_when_parameter_already_has_button(self) -> None:
        """A Parameter constructed with a Button trait would end up with two Buttons."""
        _register_probe_node()
        node = _AccessProbeNode(name="probe")

        param = Parameter(
            name="model",
            type="str",
            default_value="alpha",
            tooltip="",
            traits={Button(icon="star", tooltip="")},
        )
        node.add_parameter(param)

        with pytest.raises(ValueError, match="already carries a Button trait"):
            ModelAccessComponent(node=node, parameter=param, model_choices=["alpha"], default_model="alpha")


class TestEngineFailureIsFailClosedAtRuntime:
    """When the engine can't answer QueryModelAccessForNodeRequest.

    Two guarantees, tested here:

    - Setup + dropdown continue to work: construction never raises, so artists
      can still open workflows built against an unregistered node type. Every
      row and the badge do carry decoration, because fail-closed denies every
      choice -- see ``test_no_surface_blames_the_artists_license`` for which
      decoration, and why it must not be the licensing one.
    - Runtime denial checks fail CLOSED. ``query_for_denial()`` returns a
      synthesized CheckpointDenial saying the models could not be checked, so a
      developer's setup bug cannot silently let denied models through at run
      time. ``raise_if_denied()`` raises with the same reason.

    The denial's own wording stays artist-facing -- it reaches a badge and a run
    error -- so the node type and the failure kind live in a developer-facing
    WARNING log instead, where the misconfiguration is still discoverable.
    """

    def _register_library_without_probe_node(self) -> None:
        """Register a library but skip register_new_node_type for _AccessProbeNode.

        A QueryModelAccessForNodeRequest for _AccessProbeNode returns Failure.
        """
        from griptape_nodes.node_library.library_registry import (
            LibraryMetadata,
            LibraryRegistry,
            LibrarySchema,
        )

        schema = LibrarySchema(
            name=_LIBRARY_NAME,
            library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
            metadata=LibraryMetadata(
                author="t", description="d", library_version="1.0.0", engine_version="1.0.0", tags=[]
            ),
            categories=[],
            nodes=[],
        )
        LibraryRegistry.generate_new_library(library_data=schema)

    def _build_component_against_unresolved_node(self) -> ModelAccessComponent:
        """Node whose class isn't registered -> engine returns Failure at construction."""
        node = _AccessProbeNode(name="probe")
        param = Parameter(name="model", type="str", default_value="alpha", tooltip="")
        node.add_parameter(param)
        return ModelAccessComponent(node=node, parameter=param, model_choices=["alpha"], default_model="alpha")

    def test_unknown_node_type_logs_warning(self, caplog) -> None:  # noqa: ANN001
        """Failure result -> warning logged, message names the node type."""
        import logging

        self._register_library_without_probe_node()

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            self._build_component_against_unresolved_node()

        matches = [r for r in caplog.records if "Could not resolve model access" in r.message]
        assert matches, "Expected a warning log about unresolved access; got none."
        assert "_AccessProbeNode" in matches[0].message

    def test_query_for_denial_returns_synthesized_denial(self, caplog) -> None:  # noqa: ANN001
        """Failure -> query_for_denial synthesizes a CheckpointDenial (fail-closed)."""
        import logging

        self._register_library_without_probe_node()

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            helper = self._build_component_against_unresolved_node()

        denial = helper.query_for_denial("alpha")
        assert denial is not None, "Fail-closed contract: unresolved node type must not return None."
        assert any("couldn't check which models this node is allowed to use" in m for m in denial.messages())
        # The node type is developer detail: it belongs in the log, not on an artist's badge.
        assert not any("_AccessProbeNode" in m for m in denial.messages())
        assert "_AccessProbeNode" in caplog.text

    def test_raise_if_denied_raises(self, caplog) -> None:  # noqa: ANN001
        """Failure -> raise_if_denied raises the synthesized reason."""
        import logging

        self._register_library_without_probe_node()

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            helper = self._build_component_against_unresolved_node()

        with pytest.raises(RuntimeError, match="couldn't check which models this node is allowed to use") as raised:
            helper.raise_if_denied("alpha")
        assert "can't be used right now" in str(raised.value)
        assert "is not permitted" not in str(raised.value)

    def test_no_surface_blames_the_artists_license(self, caplog) -> None:  # noqa: ANN001
        """Fail-closed denies every choice, so every row and the badge carry this state at once.

        That breadth is what makes the wording matter: a dropdown where every row reads "Not
        permitted by your license" is indistinguishable from a plan that does not cover this node.
        So the detail string is not enough on its own -- the row subtitle and the badge title have
        to say "couldn't be checked" too.
        """
        import logging

        self._register_library_without_probe_node()

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            helper = self._build_component_against_unresolved_node()

        param = helper._parameter
        for row in param.ui_options["data"]:
            assert row["icon"] == "alert-triangle"
            assert row["subtitle"] == "Couldn't be checked"
        badge = param.get_badge()
        assert badge is not None
        assert badge.title == "Model Check Failed"

    def test_query_for_denial_still_ignores_non_string_values(self, caplog) -> None:  # noqa: ANN001
        """Non-string values (driver objects) bypass even the fail-closed path."""
        import logging

        self._register_library_without_probe_node()

        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            helper = self._build_component_against_unresolved_node()

        # A connected Prompt Model Config driver / Agent replaces the string
        # value with an object that carries its own model identity. The helper
        # can't gate that -- the guarantee is "we don't gate what we don't own".
        assert helper.query_for_denial({"driver": "obj"}) is None
        assert helper.query_for_denial(None) is None

    def test_success_with_empty_verdicts_is_not_a_failure(self) -> None:
        """A registered node with no model_usage yields an empty snapshot -- but NOT fail-closed.

        The engine correctly responds Success with verdicts=[] for a node
        whose declarations don't list any models. That's a valid "no gated
        models here" answer, not an error.
        """
        # Register the node with NO model_usage / model_provider_usage decls.
        _register_probe_node()  # empty declarations by default

        node = _AccessProbeNode(name="probe")
        param = Parameter(name="model", type="str", default_value="alpha", tooltip="")
        node.add_parameter(param)
        helper = ModelAccessComponent(node=node, parameter=param, model_choices=["alpha"], default_model="alpha")

        # No synthesized denial -- everything is genuinely allowed.
        assert helper.query_for_denial("alpha") is None
        # And no exception on raise_if_denied either.
        helper.raise_if_denied("alpha")


class TestOnValueChanged:
    def test_sets_badge_when_switching_to_denied_value(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")

            param = node.get_parameter_by_name("model")
            assert param is not None
            assert param.get_badge() is None  # beta is allowed at install time

            helper.on_value_changed("alpha")

            badge = param.get_badge()
            assert badge is not None
            assert "Alpha not enabled." in badge.message
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_clears_badge_when_switching_to_allowed_value(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            # default_model="beta" (permitted) so the constructor doesn't auto-move away
            # from a denied initial value. We then simulate the artist manually selecting
            # 'alpha' by calling on_value_changed directly.
            _node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            helper.on_value_changed("alpha")
            assert param.get_badge() is not None

            helper.on_value_changed("beta")
            assert param.get_badge() is None
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_clears_badge_on_non_string_value(self) -> None:
        """A driver / Agent connection replaces the string value with an object.

        In that state the dropdown isn't the source of truth for the model
        anymore, so the badge must clear.
        """
        node, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        param = node.get_parameter_by_name("model")
        assert param is not None

        helper.on_value_changed({"driver": "something"})
        assert param.get_badge() is None


class TestRefreshAndQueryForDenial:
    def test_query_for_denial_returns_denial_for_denied_model(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")

            denial = helper.query_for_denial("alpha")
            assert denial is not None
            assert denial.messages() == ["Alpha not enabled."]

            assert helper.query_for_denial("beta") is None
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_query_for_denial_honors_a_grant_made_since_the_last_refresh(self, engine: Engine) -> None:
        """The run-path re-query must work in BOTH directions, not just allow -> deny.

        The snapshot is captured at construction/refresh time. If a cached denial short-circuited
        the live re-query, a studio that GRANTS a permission mid-session would leave artists blocked
        with "not permitted" until something happened to call refresh() -- and a grant is precisely
        the case where re-asking live matters.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")
            assert helper.query_for_denial("alpha") is not None
        finally:
            # Policy relaxed. No refresh() -- the run path alone must notice.
            engine.event_manager.remove_authorization_hook(deny_alpha)

        assert helper.query_for_denial("alpha") is None

    def test_an_unanswerable_live_requery_falls_back_to_the_cached_denial(self, engine: Engine) -> None:  # noqa: ARG002 - boots the ambient engine
        """A transient lookup failure must not forget a denial we already hold.

        The run path re-asks policy live so grants are honored. If that query cannot be answered
        (library reloaded or unregistered mid-session) returning None would run a model the cached
        snapshot knows is forbidden.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        current_engine().event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")
            assert helper.query_for_denial("alpha") is not None

            # The live re-query now comes back unanswerable.
            with patch(
                "griptape_nodes.retained_mode.engine.Engine.handle_request",
                return_value=QueryModelAccessForNodeResultFailure(result_details="library unregistered"),
            ):
                assert helper.query_for_denial("alpha") is not None
        finally:
            current_engine().event_manager.remove_authorization_hook(deny_alpha)

    def test_query_for_denial_ignores_non_string_values(self) -> None:
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        assert helper.query_for_denial(None) is None
        assert helper.query_for_denial({"driver": "obj"}) is None
        assert helper.query_for_denial(123) is None

    def test_query_for_denial_returns_none_for_unknown_dropdown_name(self) -> None:
        """An id not in the catalog (typo / stale saved workflow) falls through to None.

        The helper only knows about ids it saw in the initial denial-map fetch.
        A candidate outside that set can't be gated -- internal engine errors
        must not gate user work, so we return None rather than raise.
        """
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        assert helper.query_for_denial("never-heard-of-this-model") is None

    def test_refresh_picks_up_hook_change(self, engine: Engine) -> None:
        """refresh() re-fetches the denial map so a policy change becomes visible."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        node, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        param = node.get_parameter_by_name("model")
        assert param is not None
        # Initially: no hook, alpha allowed, no badge.
        assert param.get_badge() is None

        # Now register a hook AFTER install; the helper has stale cache.
        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node.set_parameter_value("model", "alpha")
            # on_value_changed uses the STALE cache -- badge should NOT be set yet.
            helper.on_value_changed("alpha")
            assert param.get_badge() is None

            # After refresh, the helper sees the current hook decision and applies the badge.
            helper.refresh()
            badge = param.get_badge()
            assert badge is not None
            assert "Alpha not enabled." in badge.message
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestRaiseIfDenied:
    def test_raises_runtimeerror_with_denial_reason(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")

            with pytest.raises(RuntimeError, match="Alpha not enabled"):
                helper.raise_if_denied("alpha")
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_does_not_raise_when_allowed(self) -> None:
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")
        # Should not raise:
        helper.raise_if_denied("alpha")
        helper.raise_if_denied("beta")

    def test_does_not_raise_on_non_string_value(self) -> None:
        """A driver / Agent connection carries model identity itself; bypass the gate."""
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")
        helper.raise_if_denied(None)
        helper.raise_if_denied({"driver": "obj"})


class TestRefreshButton:
    def test_refresh_button_click_rebuilds_state(self, engine: Engine) -> None:
        """The inline Button trait's on_click hook invokes refresh()."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        node, _helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        param = node.get_parameter_by_name("model")
        assert param is not None
        buttons = param.find_elements_by_type(Button)
        assert len(buttons) == 1
        button = buttons[0]

        # Set stored value to alpha and register a deny hook that only reaches
        # the helper after refresh.
        node.set_parameter_value("model", "alpha")

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            # Call the on_click handler the way the Button trait would.
            assert button.on_click_callback is not None
            button.on_click_callback(button, None)  # type: ignore[arg-type]

            badge = param.get_badge()
            assert badge is not None
            assert "Alpha not enabled." in badge.message
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestSuccessFailureUsagePattern:
    def test_query_for_denial_supports_early_return_without_raising(self, engine: Engine) -> None:
        """A SuccessFailure-style caller can inspect the denial and route without an exception.

        Verifies that the helper never raises on its own -- the caller decides
        the failure idiom. This is the contract that lets GriptapeProxyNode
        subclasses call `_set_status_results(was_successful=False, ...)` cleanly.
        """
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="beta")

            # Node-side pattern: inspect and route, no exception.
            routed_to_failure = False
            failure_reason: str | None = None

            denial = helper.query_for_denial("alpha")
            if denial is not None:
                routed_to_failure = True
                failure_reason = denial.reason()

            assert routed_to_failure is True
            assert failure_reason == "Alpha not enabled."
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestModelChoicesProperty:
    def test_returns_copy_of_choices(self) -> None:
        """`.model_choices` returns a defensive copy so callers can't mutate the internal list."""
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        choices = helper.model_choices
        assert choices == ["alpha", "beta"]

        # Mutating the returned list does NOT affect the helper's own list.
        choices.append("gamma")
        assert helper.model_choices == ["alpha", "beta"]


class TestReinstallOptions:
    def test_reinstall_puts_options_and_decoration_back(self, engine: Engine) -> None:
        """After remove_trait(Options), reinstall_options() re-adds it with decoration + badge."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            # default_model="beta" (permitted) so construction doesn't relocate away
            # from a denied initial value. Then flip the stored value to denied 'alpha'
            # so the reinstall path has a badge to restore.
            _node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            helper.on_value_changed("alpha")  # apply the "we're viewing alpha" state
            _node.set_parameter_value("model", "alpha", initial_setup=True)

            # Simulate what a node does when a driver connects: strip Options entirely.
            options_traits = param.find_elements_by_type(Options)
            for trait in options_traits:
                param.remove_trait(trait_type=trait)
            param.clear_badge()
            assert len(param.find_elements_by_type(Options)) == 0
            assert param.get_badge() is None

            # Now the node reinstalls after driver disconnect:
            helper.reinstall_options()

            assert len(param.find_elements_by_type(Options)) == 1
            # Decoration and badge return.
            badge = param.get_badge()
            assert badge is not None
            assert "Alpha not enabled." in badge.message
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestDeprecatedValuesValidation:
    """deprecated_values is validated at construction, same as the component's other preconditions."""

    def test_raises_when_a_value_is_not_a_current_choice(self) -> None:
        # The message must name the offending canonical value ('gamma'), not the
        # legacy key ('Alpha') -- naming the key sends the reader to the wrong fix.
        with pytest.raises(ValueError, match="not in model_choices: 'gamma'"):
            _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="alpha",
                deprecated_values={"Alpha": "gamma"},
            )

    def test_raises_when_a_key_collides_with_a_current_choice(self) -> None:
        with pytest.raises(ValueError, match="already a current choice: 'beta'"):
            _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="alpha",
                deprecated_values={"beta": "alpha"},
            )

    def test_raises_when_default_model_is_a_deprecated_key(self) -> None:
        """A legacy key as default_model would make pick_permitted_default lie.

        Denials are keyed by provider id, so a legacy key never appears in them
        and would always look permitted -- leaving a denied model selected with
        no badge. Caught at construction instead.
        """
        with pytest.raises(ValueError, match="default_model 'Alpha', which is not one of model_choices"):
            _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="Alpha",
                deprecated_values={"Alpha": "alpha"},
            )

    def test_raises_when_default_model_is_not_a_choice_at_all(self) -> None:
        with pytest.raises(ValueError, match="default_model 'gamma', which is not one of model_choices"):
            _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="gamma",
            )


class TestDeprecatedValuesMigration:
    """A legacy stored value is accepted wherever assigned, migrated, and never offered as a fresh selection.

    Every migration here targets ``"beta"``, which is deliberately NOT
    ``choices[0]``. ``Options`` rewrites a value outside ``choices`` to
    ``choices[0]``, so a test whose expected result IS ``choices[0]`` would pass
    even if migration never ran.
    """

    def test_legacy_value_is_accepted_and_migrated_on_assignment(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )

        node.set_parameter_value(param.name, "Beta")

        assert node.get_parameter_value(param.name) == "beta"

    def test_legacy_value_is_migrated_on_the_workflow_load_path(self) -> None:
        """The regression that matters most: workflow load sets values with initial_setup=True.

        Converters run on every set_parameter_value call regardless of
        initial_setup, so a legacy value is migrated on this path exactly the
        same as on an artist-driven change -- it is never left un-migrated
        just because before_value_set / after_value_set didn't fire.
        """
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )

        node.set_parameter_value(param.name, "Beta", initial_setup=True)

        assert node.get_parameter_value(param.name) == "beta"

    def test_legacy_value_is_in_options_choices_but_not_in_ui_options_data(self) -> None:
        """A legacy value must be accepted (in the trait's choices) but never offered (not in the UI rows)."""
        _node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )

        (options_trait,) = param.find_elements_by_type(Options)
        assert "Beta" in options_trait.choices

        data_names = {row["name"] for row in param.ui_options["data"]}
        assert data_names == {"alpha", "beta"}

    def test_constructor_migrates_an_already_stored_legacy_value(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            initial_stored_value="Beta",
            deprecated_values={"Beta": "beta"},
        )

        assert node.get_parameter_value(param.name) == "beta"

    def test_a_legacy_value_shaped_like_a_catalog_key_migrates(self) -> None:
        """Legacy keys are arbitrary tokens, not just old display labels.

        A node whose dropdown once stored the catalog's own key for a model
        declares that migration path here like any other. Nothing about the
        key's shape is special to the component.
        """
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            initial_stored_value="gtc_test_beta",
            deprecated_values={"gtc_test_beta": "beta"},
        )

        assert node.get_parameter_value(param.name) == "beta"


class TestKeepUnlistedValues:
    """A saved model the list does not offer stays as saved, and is reported by name.

    The report goes through the existing selection gate (``selection_denial`` /
    ``raise_if_selection_denied``), not a separate method. The kept value is
    deliberately not ``choices[0]``, so a test cannot pass because ``Options``
    snapped it there.
    """

    def test_an_unlisted_value_is_snapped_to_the_first_choice_by_default(self) -> None:
        node, helper, param = _build_probe_node_with_component(model_choices=["alpha", "beta"], default_model="beta")

        node.set_parameter_value(param.name, "gamma", initial_setup=True, skip_before_value_set=True)

        assert node.get_parameter_value(param.name) == "alpha"
        assert helper.selection_denial() is None
        helper.raise_if_selection_denied()

    def test_an_unlisted_value_is_kept_on_the_workflow_load_path(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )

        node.set_parameter_value(param.name, "gamma", initial_setup=True, skip_before_value_set=True)

        assert node.get_parameter_value(param.name) == "gamma"

    def test_selection_denial_names_the_unlisted_model(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        denial = helper.selection_denial()

        assert denial is not None
        assert "'gamma'" in denial.reason()

    def test_raise_if_selection_denied_names_the_unlisted_model(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        with pytest.raises(RuntimeError, match="'gamma'"):
            helper.raise_if_selection_denied()

    def test_a_listed_value_has_no_error(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "alpha")

        assert helper.selection_denial() is None
        helper.raise_if_selection_denied()

    def test_a_legacy_value_still_migrates(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
            keep_unlisted_values=True,
        )

        node.set_parameter_value(param.name, "Beta", initial_setup=True)

        assert node.get_parameter_value(param.name) == "beta"
        assert helper.selection_denial() is None

    def test_the_unlisted_value_is_not_offered(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )

        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        assert [row["name"] for row in param.ui_options["data"]] == ["alpha", "beta"]
        (options_trait,) = param.find_elements_by_type(Options)
        assert "gamma" not in options_trait.choices

    def test_reinstalled_options_still_keep_unlisted_values(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        helper.reinstall_options()

        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        assert node.get_parameter_value(param.name) == "gamma"

    def test_a_connected_driver_has_no_error(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, object(), initial_setup=True)

        assert helper.selection_denial() is None

    def test_an_unlisted_value_is_badged_on_the_workflow_load_path(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )

        node.set_parameter_value(param.name, "gamma", initial_setup=True, skip_before_value_set=True)

        badge = param.get_badge()
        assert badge is not None
        assert badge.title == "Model Not Available"
        assert "`gamma`" in badge.message
        assert "license" not in badge.message.lower()

    def test_picking_a_listed_value_clears_the_unlisted_badge(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        node.set_parameter_value(param.name, "alpha")
        helper.on_value_changed("alpha")

        assert param.get_badge() is None

    def test_selection_denial_message_does_not_call_an_unlisted_model_unpermitted(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        message = helper.selection_denial_message()

        assert message is not None
        assert "'gamma'" in message
        assert "not permitted" not in message

    def test_raise_if_selection_denied_does_not_call_an_unlisted_model_unpermitted(self) -> None:
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"], default_model="beta", keep_unlisted_values=True
        )
        node.set_parameter_value(param.name, "gamma", initial_setup=True)

        with pytest.raises(RuntimeError) as raised:
            helper.raise_if_selection_denied()

        assert "not permitted" not in str(raised.value)


class TestAllowCustomValues:
    """An artist can type any model id, and the license is asked about that id by name."""

    @staticmethod
    def _build() -> tuple[_AccessProbeNode, ModelAccessComponent, Parameter]:
        return _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="beta",
            deprecated_values={"retired": "alpha"},
            allow_custom_values=True,
        )

    def test_a_typed_model_is_kept_and_runs(self) -> None:
        node, helper, param = self._build()

        node.set_parameter_value(param.name, "gamma")

        assert node.get_parameter_value(param.name) == "gamma"
        assert helper.selection_denial() is None
        assert param.get_badge() is None

    def test_the_parameter_is_offered_as_a_typeahead_over_the_listed_models(self) -> None:
        _node, helper, param = self._build()

        assert param.ui_options["allow_custom"] is True
        assert [row["name"] for row in param.ui_options["data"]] == ["alpha", "beta"]

        helper.reinstall_options()

        assert param.ui_options["allow_custom"] is True

    def test_a_retired_model_still_migrates(self) -> None:
        node, _helper, param = self._build()

        node.set_parameter_value(param.name, "retired")

        assert node.get_parameter_value(param.name) == "alpha"

    def test_an_allowlist_refuses_a_typed_model_it_does_not_name(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def allow_only_beta(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_beta":  # type: ignore[attr-defined]
                return None
            return CheckpointDenial(failures=(CheckpointFailure(detail="Not on the list."),))

        engine.event_manager.add_authorization_hook(allow_only_beta)
        try:
            node, helper, param = self._build()
            node.set_parameter_value(param.name, "gamma", initial_setup=True, skip_before_value_set=True)

            message = helper.selection_denial_message()
            assert message is not None
            assert "'gamma' is not permitted" in message
            badge = param.get_badge()
            assert badge is not None
            assert badge.title == "Model Not Permitted"

            node.set_parameter_value(param.name, "beta")
            assert helper.selection_denial() is None
        finally:
            engine.event_manager.remove_authorization_hook(allow_only_beta)

    def test_a_denylist_refuses_only_the_typed_model_it_names(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_gamma(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "provider/gamma":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Gamma not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_gamma)
        try:
            _node, helper, _param = self._build()

            assert helper.query_for_denial("gamma") is not None
            assert helper.query_for_denial("gamma-2") is None
        finally:
            engine.event_manager.remove_authorization_hook(deny_gamma)

    def test_a_typed_model_is_refused_when_the_license_cannot_be_checked(self) -> None:
        node, helper, param = self._build()
        node.set_parameter_value(param.name, "gamma")

        with patch(
            "griptape_nodes.retained_mode.engine.Engine.handle_request",
            return_value=QueryModelAccessForNodeResultFailure(result_details="library unregistered"),
        ):
            message = helper.selection_denial_message()
            assert message is not None
            assert "'gamma' can't be used right now" in message
            assert "not permitted" not in message

            helper.on_value_changed("gamma")
            badge = param.get_badge()
            assert badge is not None
            assert badge.title == "Model Check Failed"
            assert "not permitted" not in (badge.message or "")

            assert helper.query_for_denial("alpha") is None

    def test_it_cannot_be_combined_with_keep_unlisted_values(self) -> None:
        with pytest.raises(ValueError, match="pass only one"):
            _build_probe_node_with_component(
                model_choices=["alpha", "beta"],
                default_model="beta",
                keep_unlisted_values=True,
                allow_custom_values=True,
            )


class TestMigrateValue:
    def test_returns_canonical_choice_for_a_legacy_value(self) -> None:
        _node, helper, _param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )

        assert helper.migrate_value("Beta") == "beta"

    def test_returns_none_for_a_current_choice(self) -> None:
        _node, helper, _param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )

        assert helper.migrate_value("beta") is None

    def test_returns_none_for_an_unknown_value(self) -> None:
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        assert helper.migrate_value("never-heard-of-it") is None

    def test_returns_none_for_non_string_input(self) -> None:
        _, helper = _install_probe_node_with_helper(model_choices=["alpha", "beta"], default_model="alpha")

        assert helper.migrate_value(None) is None
        assert helper.migrate_value(123) is None


class TestReinstallOptionsKeepsLegacyValues:
    def test_reinstall_puts_legacy_values_back_into_choices(self) -> None:
        """reinstall_options() rebuilds Options with the same choices + legacy union.

        A node that strips Options when a driver connects, then reinstalls it
        when the driver is removed, must not lose the ability to accept a legacy
        value -- otherwise loading an old workflow after a driver round-trip
        snaps the value to choices[0].
        """
        _node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )
        for trait in param.find_elements_by_type(Options):
            param.remove_trait(trait_type=trait)

        helper.reinstall_options()

        (options_trait,) = param.find_elements_by_type(Options)
        assert "Beta" in options_trait.choices
        assert {row["name"] for row in param.ui_options["data"]} == {"alpha", "beta"}


class TestReinstallOptionsReplaces:
    def test_reinstall_with_options_present_leaves_exactly_one(self) -> None:
        """add_trait appends, so reinstall must remove the old Options itself."""
        _node, helper, param = _build_probe_node_with_component(model_choices=["alpha", "beta"], default_model="alpha")
        (original,) = param.find_elements_by_type(Options)

        helper.reinstall_options()

        (replacement,) = param.find_elements_by_type(Options)
        assert replacement is not original


def _replay_saved_dropdown(param: Parameter, *, choices: list[str]) -> None:
    """What a saved workflow does after building the node: restore the dropdown it was saved with."""
    (options_trait,) = param.find_elements_by_type(Options)
    options_trait.apply_state({"choices": choices})
    param.ui_options = {**param.ui_options, "data": [{"name": choice} for choice in choices]}


class TestStaleSavedDropdownRepair:
    """A workflow saved before a model was retired replays that model's dropdown on load."""

    def test_replayed_choices_and_rows_are_replaced_by_the_current_models(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])

        node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        (options_trait,) = param.find_elements_by_type(Options)
        assert options_trait.choices == ["alpha", "beta", "retired"]
        assert [row["name"] for row in param.ui_options["data"]] == ["alpha", "beta"]
        assert node.get_parameter_value(param.name) == "beta"

    def test_a_retired_value_lands_on_its_replacement(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])

        node.set_parameter_value(param.name, "retired", initial_setup=True, skip_before_value_set=True)

        assert node.get_parameter_value(param.name) == "beta"

    def test_the_repaired_dropdown_keeps_a_single_options_trait(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        (stale_options,) = param.find_elements_by_type(Options)
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])

        node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        (options_trait,) = param.find_elements_by_type(Options)
        assert options_trait is not stale_options

    def test_the_repair_warns_and_names_the_retired_models(self, caplog: pytest.LogCaptureFixture) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        messages = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
        assert len(messages) == 1
        assert "'retired'" in messages[0]
        assert node.name in messages[0]

    def test_it_repairs_once_and_then_stays_quiet(self, caplog: pytest.LogCaptureFixture) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])
        node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)
        caplog.clear()

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node.set_parameter_value(param.name, "alpha")

        assert [record for record in caplog.records if record.levelname == "WARNING"] == []

    def test_a_current_dropdown_is_left_alone_and_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"Beta": "beta"},
        )
        (original,) = param.find_elements_by_type(Options)

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        assert param.find_elements_by_type(Options) == [original]
        assert [record for record in caplog.records if record.levelname == "WARNING"] == []

    def test_a_node_that_stripped_options_is_not_given_them_back(self) -> None:
        """A node removes Options while a driver is connected; assigning a value must not undo that."""
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        for trait in param.find_elements_by_type(Options):
            param.remove_trait(trait)

        node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        assert param.find_elements_by_type(Options) == []


class TestRuntimeRepopulationIsNotRepaired:
    """A node may point the dropdown at another list on purpose; only retired models mark it stale."""

    def test_a_third_party_provider_list_survives_the_value_assignment(self, caplog: pytest.LogCaptureFixture) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        param.update_ui_options_key("data", [{"name": "llama3"}, {"name": "mistral"}])

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node._update_option_choices(param.name, ["llama3", "mistral"], "llama3")

        (options_trait,) = param.find_elements_by_type(Options)
        assert options_trait.choices == ["llama3", "mistral"]
        assert [row["name"] for row in param.ui_options["data"]] == ["llama3", "mistral"]
        assert node.get_parameter_value(param.name) == "llama3"
        assert [record for record in caplog.records if record.levelname == "WARNING"] == []

    def test_a_provider_list_that_includes_a_retired_id_survives(self, caplog: pytest.LogCaptureFixture) -> None:
        """A provider can legitimately offer an id this node has retired, alongside models it never offered."""
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        provider_models = ["retired", "llama3", "mistral"]
        param.update_ui_options_key("data", [{"name": name} for name in provider_models])

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node._update_option_choices(param.name, provider_models, "llama3")

        (options_trait,) = param.find_elements_by_type(Options)
        assert options_trait.choices == provider_models
        assert [row["name"] for row in param.ui_options["data"]] == provider_models
        assert node.get_parameter_value(param.name) == "llama3"
        assert [record for record in caplog.records if record.levelname == "WARNING"] == []

    def test_switching_back_to_the_component_choices_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        """The Griptape Cloud branch passes model_choices without the deprecated keys."""
        node, helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        param.update_ui_options_key("data", [{"name": "llama3"}, {"name": "mistral"}])
        node._update_option_choices(param.name, ["llama3", "mistral"], "llama3")

        with caplog.at_level("WARNING", logger="griptape_nodes"):
            node._update_option_choices(param.name, helper.model_choices, "alpha")
            helper.reinstall_options()

        assert node.get_parameter_value(param.name) == "alpha"
        assert [record for record in caplog.records if record.levelname == "WARNING"] == []


class TestRepairMessageOnTheNode:
    """A repaired dropdown tells the artist on the node itself, until the model next changes."""

    _MESSAGE_NAME = "model_model_list_updated"

    @staticmethod
    def _stale_node() -> tuple[_AccessProbeNode, Parameter]:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        _replay_saved_dropdown(param, choices=["alpha", "beta", "retired"])
        return node, param

    def _message(self, node: _AccessProbeNode):  # noqa: ANN202
        message = node.get_message_by_name_or_element_id(self._MESSAGE_NAME)
        assert message is not None
        return message

    def test_the_message_starts_hidden(self) -> None:
        node, _helper, _param = _build_probe_node_with_component(model_choices=["alpha", "beta"], default_model="alpha")

        assert self._message(node).ui_options["hide"] is True

    def test_a_repair_shows_a_warning_naming_the_retired_model_and_the_new_selection(self) -> None:
        node, param = self._stale_node()

        node.set_parameter_value(param.name, "retired", initial_setup=True, skip_before_value_set=True)

        message = self._message(node)
        assert message.ui_options["hide"] is False
        assert message.variant == "warning"
        assert "`retired`" in message.value
        assert "from `retired` to `beta`" in message.value
        assert "Save the workflow" in message.value

    def test_it_does_not_claim_a_change_when_the_selection_stayed_put(self) -> None:
        node, param = self._stale_node()

        node.set_parameter_value(param.name, "alpha", initial_setup=True, skip_before_value_set=True)

        assert "The selected model changed" not in self._message(node).value

    def test_the_next_model_assignment_hides_it(self) -> None:
        node, param = self._stale_node()
        node.set_parameter_value(param.name, "retired", initial_setup=True, skip_before_value_set=True)

        node.set_parameter_value(param.name, "alpha")

        assert self._message(node).ui_options["hide"] is True

    def test_nothing_is_shown_when_there_was_nothing_to_repair(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )

        node.set_parameter_value(param.name, "beta", initial_setup=True, skip_before_value_set=True)

        assert self._message(node).ui_options["hide"] is True

    def test_a_provider_list_never_shows_it(self) -> None:
        node, _helper, param = _build_probe_node_with_component(
            model_choices=["alpha", "beta"],
            default_model="alpha",
            deprecated_values={"retired": "beta"},
        )
        param.update_ui_options_key("data", [{"name": "llama3"}, {"name": "mistral"}])

        node._update_option_choices(param.name, ["llama3", "mistral"], "llama3")

        assert self._message(node).ui_options["hide"] is True


class TestSelectionReadingApi:
    """The component owns the parameter, so callers never re-derive the current value."""

    def test_parameter_name_and_selected_value_read_the_owned_parameter(self) -> None:
        node, helper, param = _build_probe_node_with_component(model_choices=["alpha", "beta"], default_model="alpha")

        assert helper.parameter_name == param.name
        assert helper.selected_value == "alpha"

        node.set_parameter_value(param.name, "beta")
        assert helper.selected_value == "beta"

    def test_selection_denial_gates_the_current_selection(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            assert helper.selection_denial() is None

            node.set_parameter_value(param.name, "alpha", initial_setup=True)
            denial = helper.selection_denial()
            assert denial is not None
            assert denial.messages() == ["Alpha not enabled."]
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_raise_if_selection_denied_raises_for_the_current_selection(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            helper.raise_if_selection_denied()  # permitted: must not raise

            node.set_parameter_value(param.name, "alpha", initial_setup=True)
            with pytest.raises(RuntimeError, match="not permitted"):
                helper.raise_if_selection_denied()
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_selection_denial_message_names_a_license_denial(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            assert helper.selection_denial_message() is None

            node.set_parameter_value(param.name, "alpha", initial_setup=True)
            assert helper.selection_denial_message() == "Model 'alpha' is not permitted. Alpha not enabled."
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_on_value_set_ignores_other_parameters(self, engine: Engine) -> None:
        """The component filters for its own parameter so nodes can forward unconditionally."""
        from griptape_nodes.exe_types.core_types import Parameter
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            node, helper, param = _build_probe_node_with_component(
                model_choices=["alpha", "beta"], default_model="beta"
            )
            other = Parameter(name="unrelated", type="str", tooltip="")
            node.add_parameter(other)

            helper.on_value_set(other, "alpha")
            assert param.get_badge() is None

            helper.on_value_set(param, "alpha")
            assert param.get_badge() is not None
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)


class TestConstructionQueries:
    """An editor drop or workflow load queries from __init__, so decoration is right immediately.

    This component has no ``validate_before_node_run`` equivalent, so a snapshot taken any
    later than construction leaves both the decoration and the default relocation waiting on
    a hand refresh.
    """

    def test_denial_decoration_and_default_relocation_happen_at_construction(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_registry import LibraryRegistry
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            with LibraryRegistry.constructing_node():
                node, _helper, param = _build_probe_node_with_component(
                    model_choices=["alpha", "beta"], default_model="alpha"
                )
            data_by_name = {row["name"]: row for row in param.ui_options["data"]}
            assert data_by_name["alpha"]["icon"] == "shield-off"
            assert data_by_name["beta"].get("icon") != "shield-off"
            # The denied default is relocated to the permitted choice.
            assert node.get_parameter_value(param.name) == "beta"
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)

    def test_query_for_denial_enforces_without_a_refresh(self, engine: Engine) -> None:
        """Run-time gating answers from the construction-time snapshot, with no refresh in between."""
        from griptape_nodes.node_library.library_registry import LibraryRegistry
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_alpha(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_test_alpha":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Alpha not enabled."),))
            return None

        engine.event_manager.add_authorization_hook(deny_alpha)
        try:
            with LibraryRegistry.constructing_node():
                _node, helper, _param = _build_probe_node_with_component(
                    model_choices=["alpha", "beta"], default_model="beta"
                )
            assert helper.query_for_denial("alpha") is not None
            assert helper.query_for_denial("beta") is None
        finally:
            engine.event_manager.remove_authorization_hook(deny_alpha)
