"""Model-access parameter component for license/policy-gated dropdowns.

Owns the model list and decorates a node's model-selection ``Parameter`` with
an ``Options`` trait, an inline ``Button`` refresh trait, per-row readable
labels, per-row entitlement icons + subtitles, an error badge on denied
selections, and runtime denial queries. Node identity (parameter name, type,
input_types, tooltip) stays with the node so saved workflows round-trip
byte-identically.

Labels are display-only. A row's ``name`` remains the ``provider_model_id``, so
what the parameter stores, what the proxy receives, and what provenance metadata
records are all unchanged by how a row reads. See ``_build_ui_options``.

``model_choices`` are ``provider_model_id``s, which the component resolves to
the catalog ``model_id`` the permission layer gates on. ``deprecated_values``
covers the values a parameter stored before it adopted that convention (an old
display label, a retired provider id): each is accepted wherever a value is
assigned, migrated to its canonical choice, and never offered as a fresh
selection.

Policy itself lives in ``model_policy``, shared with ``HuggingFaceModelParameter``
(which builds its choices by scanning the local HuggingFace cache instead of from
a declared list). The two components own their ``Parameter`` differently and do
not compose, but they must not disagree about whether a model is permitted, so
the snapshot, the query, and the denial wording are common. This component
enumerates its choices at authoring time, so it leaves
``refuse_unrecognized`` off: a listed id absent from the catalog is an
already-vetted value rather than something to gate user work on. A typed id
(``allow_custom_values``) was never vetted, so the engine is asked about it.

Usage — one construction step per parameter:

    class DescribeImage(ControlNode):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            model_param = Parameter(
                name="model",
                type="str",
                input_types=["str", "Prompt Model Config"],
                default_value=DEFAULT_MODEL,
                ...,
                # NO traits={Options(...)} -- component adds Options + Button itself.
            )
            self.add_parameter(model_param)
            self._model_access = ModelAccessComponent(
                node=self,
                parameter=model_param,
                model_choices=MODEL_CHOICES,
                default_model=DEFAULT_MODEL,
            )

The component's constructor does everything in one step: fetches the initial
snapshot, validates the parameter, adds the ``Options`` + ``Button`` traits,
sets ``ui_options`` for per-row decoration, applies the initial badge for the
current stored value, and — if the caller's ``default_value`` is denied but a
different value is currently permitted — resets the parameter's stored value
to a permitted alternative via ``set_parameter_value(..., initial_setup=True)``.
The parameter's declarative ``default_value`` is untouched.

Nodes then forward ``after_value_set`` to ``self._model_access.on_value_set(
parameter, value)`` -- the component filters for its own parameter -- and pick a
failure-routing idiom that matches their base class:

  - ControlNode / raise-based execute paths call ``raise_if_selection_denied()``.
  - SuccessFailureNode / GriptapeProxyNode nodes call ``selection_denial()``
    and route the reason into ``self._set_status_results(was_successful=False,
    result_details=denial.reason())``.
  - A caller that leads the reason with wording of its own, such as "is not
    permitted", calls ``selection_denial_message()`` instead, which words the
    sentence for the kind of denial.

Both read the current selection off the parameter the component owns, so a node
never restates its own parameter's name. ``query_for_denial(value)`` and
``raise_if_denied(value)`` remain for the rare caller holding a model id from
somewhere other than the dropdown.

A saved value outside ``model_choices`` that no ``deprecated_values`` key
covers is replaced with ``choices[0]`` by default. A node whose list used to be
open-ended (fetched from the provider, say) passes ``keep_unlisted_values=True``
instead: the value is stored as saved, and the existing selection gate --
``query_for_denial`` / ``raise_if_denied`` / ``selection_denial`` /
``raise_if_selection_denied`` -- reports it, naming that model, so the run
fails the same way a license denial does rather than quietly using another.
The parameter's badge names it too, worded as an unlisted model rather than
a license verdict.

A node that can run any model its provider serves passes
``allow_custom_values=True``. The list becomes suggestions, the artist can type
any model id, and the license is asked about a typed id as the catalog model it
names, or as ``<provider>/<model>`` when the catalog has no match.

Nodes that reinstall the ``Options`` trait themselves (e.g. after a driver
disconnect) call ``reinstall_options()`` to put the component's trait +
decoration + badge back in place.

Composition (not inheritance) is deliberate. Three reasons:

1. **Base class diversity.** The candidate node set inherits from at least
   4 different bases -- ``ControlNode``, ``GriptapeProxyNode`` (3 levels deep
   over ``SuccessFailureNode(BaseNode)``), and config-node bases. A mixin
   would force an MRO on every consumer and collide with existing hierarchies
   (especially ``GriptapeProxyNode``'s). Composition is base-class-agnostic.
2. **Namespace hygiene.** A mixin adds ~7 public methods (``refresh``,
   ``on_value_changed``, ``query_for_denial``, ``raise_if_denied``, etc.) to
   the node's public surface. ``refresh`` in particular is a common name that
   could clash with existing node methods. Composition keeps them scoped to
   ``self._model_access.foo(...)``.
3. **Multiple instances per node.** A node with two model-selection
   parameters (a prompt model + an image model, for example) trivially holds
   two component instances. A mixin can't be instantiated twice on one class.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from griptape_nodes.exe_types.elements import parameter_messages
from griptape_nodes.exe_types.param_components.model_policy import (
    CHECK_FAILED_DECORATION,
    UNLISTED_DECORATION,
    ModelPolicySnapshot,
    apply_denial_badge,
    node_access_request,
    query_model_policy,
)
from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeResultSuccess
from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure
from griptape_nodes.traits.button import Button
from griptape_nodes.traits.options import Options

logger = logging.getLogger("griptape_nodes")

if TYPE_CHECKING:
    from griptape_nodes.exe_types.core_types import Parameter
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.traits.button import ButtonDetailsMessagePayload

_REFRESH_ICON = "list-restart"

# For a typed model when the engine can't answer. Compared by identity to word it as a failed check
# rather than a license refusal.
_UNCHECKED_DENIAL = CheckpointDenial(
    failures=(
        CheckpointFailure(
            detail=(
                "Griptape Nodes couldn't check whether your license allows this model. If its "
                "node library is reloading, wait for that to finish, then run again."
            )
        ),
    )
)


def _comparable(value: str) -> str:
    """``value`` reduced to its letters and digits, lowercased.

    Collapses the ways a catalog name and a provider id spell the same thing, so
    "GPT-5.5" and ``gpt-5.5`` compare equal.
    """
    return "".join(character for character in value.lower() if character.isalnum())


def _id_adds_detail(display_name: str, provider_model_id: str) -> bool:
    """Whether ``provider_model_id`` carries something its display name drops.

    "Seedream 5.0 Pro" hides the vendor prefix and build date in
    ``dola-seedream-5-0-pro-260628``, so the id earns a second line on the row.
    Most of the catalog does not: "GPT-5.5" and ``gpt-5.5`` differ only in
    punctuation, and ``o3``'s display name IS ``o3``, so repeating the id there
    only doubles the row height with the text already above it.
    """
    return _comparable(display_name) != _comparable(provider_model_id)


class ModelAccessComponent:
    """Composition helper for a model-selection dropdown that respects license policy.

    Node constructs its Parameter (owning name / type / input_types / tooltip /
    default_value / ui_options), calls ``node.add_parameter(parameter)``, then
    passes the Parameter to this component's constructor. The constructor
    installs an ``Options`` trait with the component's ``model_choices``,
    installs a ``Button`` refresh trait, sets ``ui_options`` for per-row
    entitlement decoration, and applies the initial badge if the current
    stored value is denied. If the parameter's ``default_value`` is denied but
    a different choice is currently permitted, the constructor resets the
    stored value to that permitted default (the declarative ``default_value``
    is left unchanged).

    Runtime methods -- ``query_for_denial(value)`` / ``raise_if_denied(value)``
    -- gate the node's execute path against the current policy.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        node: BaseNode,
        parameter: Parameter,
        model_choices: list[str],
        default_model: str,
        deprecated_values: dict[str, str] | None = None,
        keep_unlisted_values: bool = False,
        allow_custom_values: bool = False,
    ) -> None:
        """Attach the component to an already-added Parameter and decorate it.

        ``deprecated_values`` maps a historical stored value to the current
        choice it becomes. Every value in the mapping must be one of
        ``model_choices``, and no key may itself already be a current choice;
        either problem raises at construction.

        A legacy value is accepted wherever it is assigned -- the ``Options``
        trait's ``choices`` include it -- but migrated to its canonical choice
        by a converter, and never offered as a fresh selection: the dropdown's
        ``ui_options["data"]`` rows come from ``model_choices`` alone. The
        parameter's current stored value is migrated the same way at
        construction, before the denied-default relocation described in the
        class docstring.

        ``keep_unlisted_values`` stores a value outside both ``model_choices``
        and ``deprecated_values`` as it is, rather than replacing it with
        ``choices[0]``. That holds on every assignment, not only workflow load,
        so a script or an upstream string is not rejected when it is set either.
        The dropdown still offers only ``model_choices``. The parameter shows a
        "Model Not Available" badge naming the value, and the existing selection
        gate reports it itself -- see ``query_for_denial``.

        ``allow_custom_values`` accepts any model id the artist types and runs
        it if the license permits it. A typed ``deprecated_values`` key still
        migrates, so map only ids the provider no longer serves. It cannot be
        combined with ``keep_unlisted_values``, which refuses to run such a value.

        Preconditions (checked; a misuse raises rather than silently misbehaving):

        - ``parameter`` must already be attached to ``node`` (via
          ``node.add_parameter(parameter)``). Traits + badges applied to an
          unattached parameter would not emit UI events.
        - ``parameter`` must not already carry an ``Options`` or ``Button``
          trait. Adding a second ``Options`` results in an ambiguous dropdown;
          adding a second ``Button`` overloads the refresh row. Migrate the
          node to construct the parameter without those traits and let the
          component add them.
        - ``default_model`` must be one of ``model_choices``. In particular it
          may not be a ``deprecated_values`` key: legacy keys are not real
          provider ids, so they never appear in the access verdicts and would
          make ``pick_permitted_default`` report a denied model as permitted.
        """
        # Constructor inputs -- immutable across the component's lifetime.
        self._node = node
        self._parameter = parameter
        self._model_choices = list(model_choices)
        self._default_model = default_model
        self._deprecated_values = dict(deprecated_values or {})
        self._keep_unlisted_values = keep_unlisted_values
        self._allow_custom_values = allow_custom_values
        # The node's callout about a repaired dropdown. Named per parameter so a node with two
        # model parameters can hold two components.
        self._repair_message_name = f"{parameter.name}_model_list_updated"
        self._repair_message_shown = False

        # Fail-fast preconditions -- see docstring.
        self._raise_if_misconfigured()

        # Cached result of the last QueryModelAccessForNodeRequest. Replaced
        # atomically on refresh so its two lookup tables never drift. See
        # ModelPolicySnapshot's docstring for the contract.
        self._snapshot: ModelPolicySnapshot = self._fetch_snapshot()

        # Install decoration + traits. Options accepts legacy values too, so an
        # assignment carrying one is never snapped to choices[0] before the
        # migration converter (added below) gets a chance to run.
        parameter.add_trait(self._build_options())
        parameter.add_trait(
            Button(
                icon=_REFRESH_ICON,
                size="icon",
                variant="secondary",
                on_click=self._on_refresh_click,
                tooltip="Refresh available models",
            )
        )
        parameter.update_ui_options(self._build_ui_options())
        parameter.add_converter(self._convert_stored_value)
        node.add_node_element(
            parameter_messages.ParameterMessage(
                name=self._repair_message_name,
                variant="warning",
                title="Model list updated",
                value="",
                markdown=True,
                hide=True,
            )
        )

        # Migrate a legacy stored value to its canonical choice before
        # considering whether that choice is currently permitted.
        current_value = self._node.get_parameter_value(parameter.name)
        migrated_value = self.migrate_value(current_value)
        if migrated_value is not None:
            self._node.set_parameter_value(parameter.name, migrated_value, initial_setup=True)
            current_value = migrated_value

        # If the caller's declared default_value is denied but another choice
        # IS permitted, move the parameter's stored value to that permitted
        # alternative so the artist opens the node with a usable selection.
        # The Parameter's declarative default_value is untouched -- the
        # override is a stored-value change only, via set_parameter_value
        # with initial_setup=True so no change events fire.
        if isinstance(current_value, str) and self._cached_denial(current_value) is not None:
            replacement = self.pick_permitted_default()
            if replacement is not None and replacement != current_value:
                self._node.set_parameter_value(parameter.name, replacement, initial_setup=True)
                current_value = replacement

        # Apply the initial badge for whatever the (possibly-moved) current value is.
        self.on_value_changed(current_value)

    @property
    def model_choices(self) -> list[str]:
        """The component's copy of the dropdown-name list. Read-only view.

        Node code that needs the list (validation branches, connection-removal
        handlers) should read from here so the component stays the single
        source of truth for what's on offer.
        """
        return list(self._model_choices)

    @property
    def parameter_name(self) -> str:
        """Name of the parameter this component decorates.

        A node base class that forwards hooks generically reads the name from
        here rather than hardcoding it, since it differs across nodes (``model``
        on most, ``model_name`` or ``model_id`` on others).
        """
        return self._parameter.name

    @property
    def selected_value(self) -> Any:
        """The parameter's current stored value.

        Typed ``Any`` rather than ``str`` on purpose: an upstream connection can
        replace the dropdown selection with a driver object, which the gating
        methods deliberately pass through untouched.
        """
        return self._node.get_parameter_value(self._parameter.name)

    def reinstall_options(self) -> None:
        """Reinstall the ``Options`` trait and reapply decoration + badge.

        Nodes that remove and later re-add ``Options`` on the model parameter
        (e.g. after a driver connection is dropped) call this to put the
        component's state back. Idempotent: safe to call when ``Options`` is
        already present -- the existing trait is removed first, because
        ``add_trait`` appends rather than replaces and a second ``Options``
        would leave two dropdowns' worth of converters and validators active.
        """
        parameter = self._parameter
        for existing in parameter.find_elements_by_type(Options):
            parameter.remove_trait(existing)
        parameter.add_trait(self._build_options())
        parameter.update_ui_options(self._build_ui_options())
        self.on_value_changed(self._node.get_parameter_value(parameter.name))

    def on_value_changed(self, value: Any) -> None:
        """Set or clear the parameter's badge based on the new value.

        Node forwards from ``after_value_set``. Cheap: local map lookup, with an
        engine round-trip only for a typed model the snapshot cannot cover. A
        driver / Agent connection replaces the string value with a non-string
        object; that clears the badge because the dropdown isn't the source of
        truth in that state.
        """
        parameter = self._parameter
        if not isinstance(value, str):
            parameter.clear_badge()
            return
        unlisted_denial = self._unlisted_denial(value)
        if unlisted_denial is not None:
            apply_denial_badge(parameter, value, unlisted_denial, decoration=UNLISTED_DECORATION)
            return
        denial = self.query_for_denial(value) if self._is_custom_value(value) else self._cached_denial(value)
        decoration = CHECK_FAILED_DECORATION if denial is _UNCHECKED_DENIAL else self._snapshot.decoration
        apply_denial_badge(parameter, value, denial, decoration=decoration)

    def on_value_set(self, parameter: Parameter, value: Any) -> None:
        """Forward from ``BaseNode.after_value_set``, ignoring every other parameter.

        A node's ``after_value_set`` fires for all of its parameters, so the
        component filters on its own before updating the badge. Nodes forward
        unconditionally and let this decide:

            def after_value_set(self, parameter, value) -> None:
                self._model_access.on_value_set(parameter, value)
                return super().after_value_set(parameter, value)
        """
        if parameter.name != self._parameter.name:
            return
        self.on_value_changed(value)

    def refresh(self) -> None:
        """Re-query the engine and rebuild the decoration + current-selection badge.

        Called by the internal refresh button; nodes can also call it directly
        (e.g. after an external event may have changed the policy).
        """
        self._snapshot = self._fetch_snapshot()
        parameter = self._parameter
        parameter.update_ui_options(self._build_ui_options())
        self.on_value_changed(self._node.get_parameter_value(parameter.name))

    def query_for_denial(self, value: Any) -> CheckpointDenial | None:
        """Ask the engine whether ``value`` is currently permitted.

        Returns the ``CheckpointDenial`` if the model is denied, else ``None``.

        The parameter type is ``Any`` on purpose: callers pass the parameter's
        stored value straight through (``self.get_parameter_value("model")``),
        and that value can legitimately be either a ``str`` (the dropdown
        selection) OR a driver object (when a Prompt Model Config / Agent is
        connected upstream). The component only gates the ``str`` case; other
        shapes bypass the gate, because a connected driver carries its own
        model identity that the component isn't the source of truth for.

        Semantics:

        - Non-string values (driver objects, ``None``, anything else): return
          ``None``. Bypasses the gate entirely -- see paragraph above.
        - A node built with ``keep_unlisted_values=True`` holding a value outside
          ``model_choices``: return a denial naming that model. Checked before
          every license question below, since a model this node does not offer
          is not something license policy was ever asked about.
        - Initial snapshot resolution failed (see ``ModelPolicySnapshot``): return
          a **synthesized** denial saying the models could not be checked. This
          is the fail-closed contract -- a broken library registration must not
          silently let denied models through.
        - A node built with ``allow_custom_values=True`` holding a typed model:
          ask the engine about the typed id, so an allowlist refuses a model it
          does not name.
        - A listed model the catalog does not describe: return ``None``. The
          library author vetted it, so we don't gate user work on it.
        - Live engine call fails or returns no verdict: return the cached verdict,
          or for a typed model, which has none, a denial saying it could not be
          checked.

        Use directly from SuccessFailureNode / GriptapeProxyNode::

            denial = self._model_access.query_for_denial(model)
            if denial is not None:
                self._set_status_results(was_successful=False,
                                         result_details=denial.reason())
                return ...  # per your base class's contract
        """
        # Connected driver / Agent (or None): the string dropdown isn't the
        # source of truth for the model in this state; bypass the gate.
        if not isinstance(value, str):
            return None
        unlisted_denial = self._unlisted_denial(value)
        if unlisted_denial is not None:
            return unlisted_denial
        # Snapshot-level refusals first: an unresolvable node (a developer setup bug must not
        # silently open the gate) and a denial policy handed us that no row can carry. Both are
        # decisions about the whole parameter, so the live per-id re-query below cannot answer
        # them -- the unattributable entry is by definition absent from `candidate_model_ids`.
        # Skipping this is how the dropdown ends up greying every row while the node still runs.
        snapshot_denial = self._snapshot.denial_for(value)
        if snapshot_denial is not None and (
            self._snapshot.failure_detail is not None or self._snapshot.unmatchable_denials
        ):
            return snapshot_denial
        # Every catalog entry behind this dropdown name: `provider_model_id` is not unique, so a
        # BYOK entry and a hosted-key entry can share one. All of them must be asked, and any
        # denial governs.
        catalog_ids = self._snapshot.catalog_ids_for(value)
        if not catalog_ids and self._is_custom_value(value):
            catalog_ids = (value,)
        if not catalog_ids:
            # Not in the catalog. `refuse_unrecognized` stays off here: these choices were
            # enumerated by the library author, so an unrecognized id is an already-vetted
            # value rather than something to gate user work on.
            return None
        # Re-ask live rather than trusting the cached verdict, so a license change since the last
        # refresh is honored at run time in BOTH directions -- a newly granted permission unblocks
        # the artist without waiting for a refresh, and a newly revoked one still denies. Returning
        # a cached denial early would make grants invisible.
        result = self._node.engine.handle_request(node_access_request(self._node, list(catalog_ids)))
        if not isinstance(result, QueryModelAccessForNodeResultSuccess) or not result.verdicts:
            # Unanswerable now (library reloaded or unregistered mid-session). Fall back to the
            # cached verdict rather than to None: forgetting a denial we already hold would run a
            # forbidden model on a transient lookup failure.
            return self._last_known_denial(value)
        return next((verdict.denial for verdict in result.verdicts if verdict.denial is not None), None)

    def raise_if_denied(self, value: Any) -> None:
        """Convenience wrapper: raise ``RuntimeError`` if ``query_for_denial`` returns a denial.

        Use from ControlNode / raise-based execute paths where the surrounding
        code expects a raised exception. SuccessFailureNode / GriptapeProxyNode
        subclasses should call ``query_for_denial`` directly instead so they
        can route the failure into ``_set_status_results``.
        """
        message = self._denial_message(value)
        if message is None:
            return
        msg = f"Cannot run {type(self._node).__name__}: {message}"
        raise RuntimeError(msg)

    def selection_denial(self) -> CheckpointDenial | None:
        """``query_for_denial`` against the current selection.

        The component owns the parameter, so it reads the stored value itself.
        Prefer this over passing ``get_parameter_value(...)`` back in: a caller
        that re-derives the value has to know the parameter's name, which varies
        per node.
        """
        return self.query_for_denial(self.selected_value)

    def selection_denial_message(self) -> str | None:
        """The artist-facing sentence for the current selection's denial, or ``None`` if it is allowed.

        Surface it as is rather than prefixing ``selection_denial().reason()`` with wording of your
        own: only the component knows whether a denial is a license verdict or a model this node
        does not offer, and the two must not read alike.
        """
        return self._denial_message(self.selected_value)

    def raise_if_selection_denied(self) -> None:
        """``raise_if_denied`` against the current selection. See ``selection_denial``."""
        self.raise_if_denied(self.selected_value)

    def pick_permitted_default(self) -> str | None:
        """Return the value the node should use as its ``default_value=``, or ``None``.

        Prefers the node's ``default_model`` when it's currently allowed. Falls
        back to the first allowed entry in ``model_choices``. Returns ``None``
        when every declared choice is currently denied.

        The denial lookup is keyed by provider id, so it only means anything
        for a real choice. ``__init__`` guarantees ``default_model`` is one of
        ``model_choices``, which is what makes the first check below sound.

        Called internally by ``__init__`` to move the parameter's stored value
        off a denied default. Kept public for callers that want to consult the
        permitted-default separately (e.g. logging, picking a value for a
        related parameter).
        """
        if self._cached_denial(self._default_model) is None:
            return self._default_model
        for choice in self._model_choices:
            if self._cached_denial(choice) is None:
                return choice
        return None

    def migrate_value(self, value: Any) -> str | None:
        """The canonical choice ``value`` migrates to if it is a deprecated key, else ``None``.

        Non-``str`` input returns ``None`` -- the same rationale as
        ``query_for_denial``: a connected driver's value isn't a dropdown token
        this component's tables cover.
        """
        if not isinstance(value, str):
            return None
        return self._deprecated_values.get(value)

    def _convert_stored_value(self, value: Any) -> Any:
        """Repair a stale saved dropdown, then migrate a legacy stored value to its canonical choice.

        Installed as a directly-attached converter (``Parameter.add_converter``)
        rather than hooked into ``before_value_set`` / ``after_value_set``,
        because ``BaseNode.set_parameter_value`` runs every converter
        unconditionally on every assignment path -- including workflow load,
        which calls it with ``initial_setup=True`` and
        ``skip_before_value_set=True`` and therefore never calls
        ``before_value_set`` at all. A converter is the only hook a saved
        workflow's stored value is guaranteed to pass through, so it is the
        only place this migration can live.

        The same property makes it the place to repair the dropdown itself. A
        saved workflow replays the dropdown it was saved with
        (``AlterParameterDetailsRequest``) after the node is built and before it
        sets the stored value, so the value's assignment is the first moment the
        node can see what the replay left behind.
        """
        retired = self._repair_stale_dropdown()
        selected = value
        migrated = self.migrate_value(value)
        if migrated is not None:
            value = migrated
        if retired and isinstance(value, str):
            # The trait converters that ran before this one belonged to the stale
            # ``Options``, so a retired value with no migration passed them. Run the
            # repaired trait's own, so it is handled like any other assignment outside
            # the list: it lands on ``choices[0]``, or is kept with ``keep_unlisted_values``.
            for options in self._parameter.find_elements_by_type(Options):
                for converter in options.converters_for_trait():
                    value = converter(value)
        if retired:
            self._show_repair_message(retired, selected=selected, current=value)
        else:
            self._hide_repair_message()
        if isinstance(value, str) and (self._unlisted_denial(value) is not None or self._is_custom_value(value)):
            # Workflow load assigns with ``initial_setup=True``, which skips ``after_value_set``,
            # so the badge for a value outside the list has to be raised here.
            self.on_value_changed(value)
        return value

    def _repair_stale_dropdown(self) -> list[str]:
        """Rebuild the ``Options`` trait and rows if a replayed workflow left retired models in them.

        Returns the retired models the saved rows named, or an empty list when it left the dropdown
        alone. A dropdown is stale when its saved rows name at least one
        ``deprecated_values`` key (a key is accepted but never offered, so such a row can only
        predate that model's retirement) and name nothing outside this node's own vocabulary of
        current choices plus deprecated keys.

        Deliberately not "the saved list differs from ``model_choices``". A node may repopulate
        this parameter on purpose -- an Agent pointing the same dropdown at a third-party
        provider's models, then assigning one of them -- and this runs on every assignment, so a
        difference test would revert that on the spot. The vocabulary condition keeps a provider's
        list safe even when it happens to include an id this node has retired, because the list
        also names models this node has never offered.

        A parameter with no ``Options`` trait is left alone. A node strips it
        deliberately while a driver is connected and puts it back through
        ``reinstall_options``.
        """
        parameter = self._parameter
        if not parameter.find_elements_by_type(Options):
            return []
        row_names = self._row_names(parameter.ui_options.get("data"))
        retired = [name for name in row_names if name in self._deprecated_values]
        if not retired:
            return []
        vocabulary = {*self._model_choices, *self._deprecated_values}
        if any(name not in vocabulary for name in row_names):
            return []

        self.reinstall_options()
        logger.warning(
            "Attempted to open the model list for parameter '%s' on node '%s'. The saved workflow listed %s, "
            "which this node no longer offers, so the list was replaced with the current models. "
            "Save the workflow to keep the update.",
            parameter.name,
            self._node.name,
            ", ".join(repr(model) for model in dict.fromkeys(retired)),
        )
        return list(dict.fromkeys(retired))

    def _show_repair_message(self, retired: list[str], *, selected: Any, current: Any) -> None:
        """Tell the artist, on the node, that its model list was updated and the file needs saving."""
        message = self._node.get_message_by_name_or_element_id(self._repair_message_name)
        if message is None:
            return
        models = ", ".join(f"`{model}`" for model in retired)
        text = f"These models are no longer available: {models}. This node's model list was updated."
        if isinstance(selected, str) and isinstance(current, str) and selected != current:
            text += f" The selected model changed from `{selected}` to `{current}`."
        text += " Save the workflow to keep the update."
        message.value = text
        self._node.show_message_by_name(self._repair_message_name)
        self._repair_message_shown = True

    def _hide_repair_message(self) -> None:
        """Hide the callout once the model is assigned again. Quiet when it is not showing."""
        if not self._repair_message_shown:
            return
        self._node.hide_message_by_name(self._repair_message_name)
        self._repair_message_shown = False

    def _raise_if_misconfigured(self) -> None:
        """Raise on any constructor misuse, before the component touches the parameter.

        Every precondition in ``__init__``'s docstring is checked here so a
        misconfigured node fails loudly at construction rather than shipping a
        dropdown that silently misbehaves.
        """
        parameter = self._parameter
        if self._keep_unlisted_values and self._allow_custom_values:
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' on node '{self._node.name}' sets both "
                "keep_unlisted_values and allow_custom_values. The first refuses to run a model outside "
                "model_choices and the second runs it, so pass only one."
            )
            raise ValueError(msg)
        if self._node.get_parameter_by_name(parameter.name) is not parameter:
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' is not attached to node "
                f"'{self._node.name}'. Call node.add_parameter(parameter) BEFORE constructing "
                "the component."
            )
            raise ValueError(msg)
        if parameter.find_elements_by_type(Options):
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' on node '{self._node.name}' "
                "already carries an Options trait. Remove traits={Options(...)} from the "
                "Parameter constructor -- ModelAccessComponent adds Options itself."
            )
            raise ValueError(msg)
        if parameter.find_elements_by_type(Button):
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' on node '{self._node.name}' "
                "already carries a Button trait. Remove it -- ModelAccessComponent adds the "
                "refresh Button itself."
            )
            raise ValueError(msg)
        choice_set = set(self._model_choices)
        if self._default_model not in choice_set:
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' on node '{self._node.name}' "
                f"declares default_model {self._default_model!r}, which is not one of model_choices. "
                "Point default_model at a current choice -- a retired value belongs in "
                "deprecated_values, not default_model."
            )
            raise ValueError(msg)
        invalid_values = sorted(
            {canonical for canonical in self._deprecated_values.values() if canonical not in choice_set}
        )
        colliding_keys = sorted(legacy for legacy in self._deprecated_values if legacy in choice_set)
        if invalid_values or colliding_keys:
            problems = []
            if invalid_values:
                problems.append(f"value(s) not in model_choices: {', '.join(repr(v) for v in invalid_values)}")
            if colliding_keys:
                problems.append(f"key(s) already a current choice: {', '.join(repr(k) for k in colliding_keys)}")
            msg = (
                f"ModelAccessComponent: parameter '{parameter.name}' on node '{self._node.name}' "
                f"deprecated_values is invalid: {'; '.join(problems)}."
            )
            raise ValueError(msg)

    def _build_options(self) -> Options:
        """The ``Options`` trait the component installs, over ``_dropdown_choices``."""
        return Options(
            choices=self._dropdown_choices(),
            allow_custom=self._allow_custom_values,
            keep_unlisted=self._keep_unlisted_values,
        )

    def _dropdown_choices(self) -> list[str]:
        """The list handed to ``Options.choices``: current choices plus legacy keys.

        ``Options`` rewrites any assigned value outside ``choices`` to
        ``choices[0]``, so the legacy keys have to be in here for a stored
        legacy value to survive long enough for the migration converter to
        translate it. They are deliberately absent from ``_build_ui_options``,
        so they are accepted but never offered.
        """
        return [*self._model_choices, *self._deprecated_values]

    def _denial_message(self, value: Any) -> str | None:
        """``query_for_denial`` as one artist-facing sentence, worded for the kind of denial."""
        denial = self.query_for_denial(value)
        if denial is None:
            return None
        if isinstance(value, str) and self._unlisted_denial(value) is not None:
            return denial.reason()
        if denial is _UNCHECKED_DENIAL or self._snapshot.failure_detail is not None:
            return f"Model '{value}' can't be used right now. {denial.reason()}"
        return f"Model '{value}' is not permitted. {denial.reason()}"

    def _unlisted_denial(self, value: str) -> CheckpointDenial | None:
        """The denial for ``value`` if it is a model this node does not offer, else ``None``.

        Only reachable on a node built with ``keep_unlisted_values=True`` and
        holding such a value. Without that flag ``Options`` replaces the value on
        assignment, or ``allow_custom_values`` makes it one the node may run.
        """
        if not self._keep_unlisted_values or value in self._model_choices:
            return None
        return CheckpointDenial(
            failures=(
                CheckpointFailure(
                    detail=(
                        f"Attempted to use model '{value}'. Failed because this node does not offer "
                        "that model. Pick a model from the list."
                    )
                ),
            )
        )

    def _last_known_denial(self, value: str) -> CheckpointDenial | None:
        """The verdict to use when the engine can't answer: the cached one, or a denial if there is none."""
        if self._snapshot.catalog_ids_for(value):
            return self._snapshot.denial_for(value)
        return _UNCHECKED_DENIAL

    def _is_custom_value(self, value: str) -> bool:
        """Whether ``value`` is a model the artist typed rather than one this node lists."""
        return self._allow_custom_values and value not in self._model_choices

    def _cached_denial(self, choice: str) -> CheckpointDenial | None:
        """The cached verdict for ``choice``, via the shared snapshot rules.

        Every decoration path goes through here rather than reading
        ``denial_by_provider_id`` directly, so rules that live on the snapshot
        (an unattributable denial escalating to the whole parameter, for
        instance) apply to this component too. Reading the table directly would
        make those rules silently HuggingFace-only.
        """
        return self._snapshot.denial_for(choice)

    def _fetch_snapshot(self) -> ModelPolicySnapshot:
        """Ask the engine for this node type's policy verdicts.

        Fails closed: an unanswerable query yields a snapshot carrying
        ``failure_detail``, so runtime checks deny rather than reading "no
        denials known" as "no denials". A node that simply declares no models
        is a valid empty snapshot, not a failure.
        """
        return query_model_policy(self._node)

    def _build_ui_options(self) -> dict[str, Any]:
        """Build the ``ui_options`` dict that decorates the dropdown row-by-row.

        Built from ``model_choices`` alone, never ``deprecated_values`` -- a
        legacy value is accepted when assigned but never offered as a fresh
        selection.

        ``name`` stays the provider id on every row: it is what the UI pairs
        against ``Options.choices``, what the parameter stores, and what the
        node sends. ``label`` is the catalog's readable name and is the ONLY
        place a display string is written -- it is deliberately not assigned to
        the parameter, so provenance metadata (which reads the stored value)
        keeps recording the exact provider id rather than a prettified name.
        A choice the catalog does not describe carries no ``label`` and renders
        as its id, which is what a dropdown did before labels existed.

        The id repeats as a ``subtitle`` only where it says something the label
        does not -- see ``_id_adds_detail``. Most of the catalog names a model
        the way its id spells it, and a second line reading ``gpt-5.5`` under
        "GPT-5.5" costs every row twice the height to say nothing.
        """
        data: list[dict[str, str]] = []
        decoration = self._snapshot.decoration
        for choice in self._model_choices:
            row: dict[str, str] = {"name": choice}
            display_name = self._snapshot.display_name_for(choice)
            if display_name is not None and display_name.strip():
                row["label"] = display_name
                if _id_adds_detail(display_name, choice):
                    row["subtitle"] = choice
            if self._cached_denial(choice) is not None:
                row["icon"] = decoration.icon
                # Outranks the id: it is the actionable line, and it keeps a denied row
                # identical to HuggingFace's. The badge still quotes the id verbatim.
                row["subtitle"] = decoration.row_subtitle
            data.append(row)
        return {
            "data": data,
            "dropdown_row_icons": True,
            "dropdown_row_subtitles": True,
        }

    def _on_refresh_click(
        self,
        _button: Button,
        _button_details: ButtonDetailsMessagePayload,
    ) -> None:
        """Handler for the inline refresh button. Delegates to ``refresh()``."""
        self.refresh()

    @staticmethod
    def _row_names(rows: Any) -> list[Any]:
        """The ``name`` of each dropdown row in ``rows``, or an empty list if ``rows`` is not a list of rows."""
        if not isinstance(rows, list):
            return []
        return [row.get("name") for row in rows if isinstance(row, dict)]
