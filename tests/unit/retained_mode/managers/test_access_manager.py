"""Unit tests for `AccessManager`: per-candidate `OFFER_MODEL` authorization queries.

Covers the three request types -- bare, node-attributed, catalog-scoped -- plus
catalog enrichment of checkpoint attributes, the hook chain's recursion-guard
behavior across a per-candidate loop, and failure paths.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.exe_types.node_types import BaseNode

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine


class _ProbeNode(BaseNode):
    """Concrete `BaseNode` used as the registered node type under test."""

    def __init__(self, name: str, metadata=None) -> None:  # noqa: ANN001
        super().__init__(name=name, metadata=metadata)


class TestAccessManager:
    """Per-candidate `OFFER_MODEL` authorization query manager."""

    _LIBRARY_NAME = "access-manager-test-library"

    @pytest.fixture(autouse=True)
    def _clean_registry(self):  # noqa: ANN202
        from griptape_nodes.node_library.library_registry import LibraryRegistry

        LibraryRegistry._clear()
        yield
        LibraryRegistry._clear()

    def _register(self, node_declarations=(), library_declarations=()):  # noqa: ANN001, ANN202
        from griptape_nodes.node_library.library_registry import (
            LibraryMetadata,
            LibraryRegistry,
            LibrarySchema,
            NodeMetadata,
        )

        schema = LibrarySchema(
            name=self._LIBRARY_NAME,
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
            _ProbeNode,
            NodeMetadata(category="t", description="d", display_name="Probe", declarations=list(node_declarations)),
        )
        return library

    @staticmethod
    def _catalog():  # noqa: ANN205
        from griptape_nodes.node_library.library_declarations import (
            KeySupport,
            Model,
            ModelCatalogLibraryProperty,
            ModelProvider,
        )

        return ModelCatalogLibraryProperty(
            providers={
                "anthropic": ModelProvider(
                    display_name="Anthropic",
                    models={
                        "gtc_claude_opus_4_7": Model(
                            display_name="Claude Opus 4.7",
                            family="Claude 4",
                            provider_model_id="claude-opus-4-7",
                            key_support=KeySupport.REQUIRES_GRIPTAPE_KEY,
                        ),
                        "gtc_claude_sonnet_4_6": Model(
                            display_name="Claude Sonnet 4.6",
                            family="Claude 4",
                            provider_model_id="claude-sonnet-4-6",
                            key_support=KeySupport.REQUIRES_GRIPTAPE_KEY,
                        ),
                    },
                )
            }
        )

    # ---------- Per-node request ----------

    def test_for_node_unknown_node_type_returns_failure(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultFailure,
        )

        result = engine.handle_request(QueryModelAccessForNodeRequest(node_type="Missing"))
        assert isinstance(result, QueryModelAccessForNodeResultFailure)
        # Message is clean prose: names the node type, no KeyError quote/tuple repr.
        details = str(result.result_details)
        assert "Missing" in details
        assert not details.startswith('"')
        assert "('" not in details

    def test_for_node_missing_in_specified_library_returns_clean_failure(
        self,
        engine: Engine,
    ) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultFailure,
        )

        self._register()

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type="NotRegistered", specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultFailure)
        # The library reports the missing node type by raising; the handler must surface its own
        # clean prose naming the node type and the library, never the exception's payload.
        details = str(result.result_details)
        assert details == (
            f"Attempted to query model access for node type 'NotRegistered'. "
            f"Failed because it is not registered in library '{self._LIBRARY_NAME}'."
        )

    def test_for_node_no_hook_all_models_allowed(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert [v.model_id for v in result.verdicts] == ["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"]
        assert all(v.denial is None for v in result.verdicts)

    def test_for_node_hook_denies_one_model_only(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"])],
            library_declarations=[self._catalog()],
        )

        def deny(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_opus_4_7":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Opus is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny)
        try:
            result = engine.handle_request(
                QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny)

        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        denied = [v for v in result.verdicts if v.denial is not None]
        allowed = [v for v in result.verdicts if v.denial is None]
        assert [v.model_id for v in denied] == ["gtc_claude_opus_4_7"]
        assert [v.model_id for v in allowed] == ["gtc_claude_sonnet_4_6"]
        assert denied[0].denial is not None
        assert denied[0].denial.messages() == ["Opus is not in your plan."]

    def test_for_node_verdict_carries_provider_model_id(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert len(result.verdicts) == 1
        assert result.verdicts[0].model_id == "gtc_claude_opus_4_7"
        assert result.verdicts[0].provider_model_id == "claude-opus-4-7"

    def test_for_node_unknown_candidate_no_catalog_enrichment(self, engine: Engine) -> None:
        """Per-node request with an EXPLICIT candidate list including an unknown id.

        Verifies the explicit-override path: the engine asks the hook for the id
        but skips enrichment since the id is not in the catalog.
        """
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(library_declarations=[self._catalog()])

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["not_in_catalog"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert result.verdicts[0].model_id == "not_in_catalog"
        assert result.verdicts[0].provider_model_id is None
        assert seen_attributes == [{"node_type": _ProbeNode.__name__, "id": "not_in_catalog"}]

    def test_for_node_uncataloged_candidate_carries_the_nodes_only_provider(self, engine: Engine) -> None:
        """A provider-scoped rule must cover a model the artist typed, not only the declared ones."""
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7"])],
            library_declarations=[self._catalog()],
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["claude-typed"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert seen_attributes == [
            {"node_type": _ProbeNode.__name__, "id": "anthropic/claude-typed", "provider_id": "anthropic"}
        ]

    def test_for_node_provider_model_name_is_asked_as_its_catalog_model(self, engine: Engine) -> None:
        """Family rules and catalog-key allowlists must cover a cataloged model the node does not declare."""
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(
                node_type=_ProbeNode.__name__,
                candidate_model_ids=["claude-sonnet-4-6"],
                specific_library_name=self._LIBRARY_NAME,
            )
        )

        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert [(v.model_id, v.provider_model_id) for v in result.verdicts] == [
            ("gtc_claude_sonnet_4_6", "claude-sonnet-4-6")
        ]

    @pytest.mark.parametrize(
        ("catalog_name", "typed"),
        [
            ("claude-4-5-sonnet", "claude-sonnet-4-5"),
            ("claude-4-5-sonnet", "claude-sonnet-4-5-20250929"),
            ("claude-haiku-4-5", "claude-haiku-4-5-20251001"),
            ("claude-sonnet-4-5", "claude-sonnet-4-5-20250929"),
        ],
    )
    def test_for_node_anthropic_alias_is_asked_as_its_catalog_model(
        self, engine: Engine, catalog_name: str, typed: str
    ) -> None:
        """A family rule that stops a Claude model in chat must stop it under the same name on a node."""
        from griptape_nodes.node_library.library_declarations import ModelProviderUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeRequest

        catalog = self._catalog()
        models = catalog.providers["anthropic"].models
        models["typed_target"] = models["gtc_claude_opus_4_7"].model_copy(update={"provider_model_id": catalog_name})
        self._register(
            node_declarations=[ModelProviderUsageNodeProperty(provider_ids=["anthropic"])],
            library_declarations=[catalog],
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=[typed],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert [(seen["id"], seen["model_families"]) for seen in seen_attributes] == [("typed_target", ["Claude 4"])]

    def test_for_node_provider_model_name_is_not_matched_to_another_provider(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelProviderUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeRequest

        self._register(
            node_declarations=[ModelProviderUsageNodeProperty(provider_ids=["ollama"])],
            library_declarations=[self._catalog()],
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["claude-sonnet-4-6"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        # `ollama` lists no catalog models, but it is still the only provider this node declares.
        assert seen_attributes == [
            {"node_type": _ProbeNode.__name__, "id": "ollama/claude-sonnet-4-6", "provider_id": "ollama"}
        ]

    def test_for_node_uncataloged_candidate_has_no_provider_when_the_node_declares_two(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import (
            ModelProviderUsageNodeProperty,
            ModelUsageNodeProperty,
        )
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeRequest

        self._register(
            node_declarations=[
                ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7"]),
                ModelProviderUsageNodeProperty(provider_ids=["ollama"]),
            ],
            library_declarations=[self._catalog()],
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["typed"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_attributes == [{"node_type": _ProbeNode.__name__, "id": "typed"}]

    def test_for_node_per_candidate_loop_does_not_trip_recursion_guard(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(library_declarations=[self._catalog()])

        seen_model_ids: list[str] = []

        def record(checkpoint: object) -> None:
            seen_model_ids.append(checkpoint.attributes["id"])  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6", "not_in_catalog"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        # Each candidate produces exactly one verdict and one hook call -- the
        # recursion guard does NOT short-circuit subsequent evaluations.
        assert seen_model_ids == ["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6", "not_in_catalog"]
        assert [v.model_id for v in result.verdicts] == seen_model_ids

    def test_for_node_action_is_offer_model(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeRequest

        self._register(library_declarations=[self._catalog()])

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["gtc_claude_opus_4_7"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_actions == ["OfferModel"]

    def test_for_node_request_derives_model_ids_from_declarations(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert [v.model_id for v in result.verdicts] == ["gtc_claude_opus_4_7"]

    def test_for_node_request_expands_provider_usage(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelProviderUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            node_declarations=[ModelProviderUsageNodeProperty(provider_ids=["anthropic"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        # Whole provider expands to its catalog models in catalog order.
        assert [v.model_id for v in result.verdicts] == ["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"]

    def test_for_node_request_with_no_model_declarations_returns_empty_verdicts(
        self,
        engine: Engine,
    ) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(library_declarations=[self._catalog()])

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(node_type=_ProbeNode.__name__, specific_library_name=self._LIBRARY_NAME)
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert result.verdicts == []

    def test_for_node_explicit_candidates_override_declarations(self, engine: Engine) -> None:
        from griptape_nodes.node_library.library_declarations import ModelUsageNodeProperty
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(
            # Node declares two models, but caller asks about only one of them.
            node_declarations=[ModelUsageNodeProperty(model_ids=["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"])],
            library_declarations=[self._catalog()],
        )

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(
                node_type=_ProbeNode.__name__,
                specific_library_name=self._LIBRARY_NAME,
                candidate_model_ids=["gtc_claude_sonnet_4_6"],
            )
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert [v.model_id for v in result.verdicts] == ["gtc_claude_sonnet_4_6"]

    def test_for_node_preserves_candidate_input_order(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForNodeRequest,
            QueryModelAccessForNodeResultSuccess,
        )

        self._register(library_declarations=[self._catalog()])

        result = engine.handle_request(
            QueryModelAccessForNodeRequest(
                node_type=_ProbeNode.__name__,
                candidate_model_ids=["gtc_claude_sonnet_4_6", "gtc_claude_opus_4_7"],
                specific_library_name=self._LIBRARY_NAME,
            )
        )
        assert isinstance(result, QueryModelAccessForNodeResultSuccess)
        assert [v.model_id for v in result.verdicts] == ["gtc_claude_sonnet_4_6", "gtc_claude_opus_4_7"]

    def test_for_node_catalog_enrichment_attributes_reach_the_hook(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForNodeRequest

        self._register(library_declarations=[self._catalog()])

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForNodeRequest(
                    node_type=_ProbeNode.__name__,
                    candidate_model_ids=["gtc_claude_opus_4_7"],
                    specific_library_name=self._LIBRARY_NAME,
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_attributes == [
            {
                "node_type": _ProbeNode.__name__,
                "id": "gtc_claude_opus_4_7",
                "provider_id": "anthropic",
                "model_families": ["Claude 4"],
            }
        ]

    # ---------- Bare request (QueryModelAccessRequest) ----------

    def test_bare_request_no_node_no_catalog_attributes(self, engine: Engine) -> None:
        """Bare request: hook sees `ID` only, even when a library is registered.

        The bare form must NOT enrich opportunistically -- it has no library scope
        to draw from, so policies operate on the bare model id regardless of what
        catalogs happen to be loaded.
        """
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessRequest,
            QueryModelAccessResultSuccess,
        )

        # Register a library whose catalog HAS the id we're about to query, just
        # to prove the bare form ignores it.
        self._register(library_declarations=[self._catalog()])

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessRequest(candidate_model_ids=["gtc_claude_opus_4_7", "anything"])
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessResultSuccess)
        # `provider_model_id` is None because the bare form does NOT consult any catalog.
        assert all(v.provider_model_id is None for v in result.verdicts)
        assert seen_attributes == [
            {"id": "gtc_claude_opus_4_7"},
            {"id": "anything"},
        ]

    def test_bare_request_hook_can_deny_on_bare_model_id(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessRequest,
            QueryModelAccessResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_opus_4_7":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Opus is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny)
        try:
            result = engine.handle_request(
                QueryModelAccessRequest(candidate_model_ids=["gtc_claude_opus_4_7", "gtc_claude_sonnet_4_6"])
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny)

        assert isinstance(result, QueryModelAccessResultSuccess)
        denied = [v for v in result.verdicts if v.denial is not None]
        assert [v.model_id for v in denied] == ["gtc_claude_opus_4_7"]

    # ---------- Catalog-scoped request (QueryModelAccessForCatalogRequest) ----------

    def test_for_catalog_enriches_when_id_resolves(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import QueryModelAccessForCatalogRequest

        self._register(library_declarations=[self._catalog()])

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryModelAccessForCatalogRequest(
                    library_name=self._LIBRARY_NAME,
                    candidate_model_ids=["gtc_claude_opus_4_7"],
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        # No "node_type" attribute -- catalog-scoped form has no node attribution.
        assert seen_attributes == [
            {
                "id": "gtc_claude_opus_4_7",
                "provider_id": "anthropic",
                "model_families": ["Claude 4"],
            }
        ]

    def test_for_catalog_unknown_library_returns_success_with_bare_verdicts(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForCatalogRequest,
            QueryModelAccessForCatalogResultSuccess,
        )

        # No library registered at this name.
        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessForCatalogRequest(
                    library_name="library-that-does-not-exist",
                    candidate_model_ids=["gtc_claude_opus_4_7"],
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessForCatalogResultSuccess)
        assert result.verdicts[0].model_id == "gtc_claude_opus_4_7"
        assert result.verdicts[0].provider_model_id is None
        # Hook still got the bare model_id, no enrichment.
        assert seen_attributes == [{"id": "gtc_claude_opus_4_7"}]

    def test_for_catalog_unknown_id_no_enrichment_but_query_still_happens(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            QueryModelAccessForCatalogRequest,
            QueryModelAccessForCatalogResultSuccess,
        )

        self._register(library_declarations=[self._catalog()])

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryModelAccessForCatalogRequest(
                    library_name=self._LIBRARY_NAME,
                    candidate_model_ids=["not_in_catalog"],
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryModelAccessForCatalogResultSuccess)
        assert result.verdicts[0].model_id == "not_in_catalog"
        assert result.verdicts[0].provider_model_id is None
        assert seen_attributes == [{"id": "not_in_catalog"}]


class TestCodecAccess:
    """`QueryCodecAccessRequest` mirrors `QueryModelAccessRequest` for codec dropdowns.

    Direction (`"read"` / `"write"`) picks the checkpoint action so a codec
    that is legal to read but not legal to encode gets different verdicts
    for the same codec name. An unknown direction is a caller bug and is
    surfaced via a Failure result, not silently defaulted.
    """

    def test_read_direction_uses_read_video_codec_action(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
            QueryCodecAccessResultSuccess,
        )

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryCodecAccessRequest(candidate_codecs=["h264"], direction=CodecAccessDirection.READ)
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryCodecAccessResultSuccess)
        assert seen_actions == ["ReadVideoCodec"]

    def test_write_direction_uses_write_video_codec_action(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
            QueryCodecAccessResultSuccess,
        )

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryCodecAccessRequest(candidate_codecs=["hevc"], direction=CodecAccessDirection.WRITE)
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryCodecAccessResultSuccess)
        assert seen_actions == ["WriteVideoCodec"]

    def test_unknown_direction_returns_failure(self, engine: Engine) -> None:
        # Exercises the runtime `case _:` guard for wire-side stray values --
        # ``direction`` is a StrEnum so pyright catches Python-side typos, but
        # a request deserialized from the WS boundary can still carry any
        # string. The handler must surface a clean Failure result rather than
        # crash on the unhandled case. ``# type: ignore`` is intentional here.
        from griptape_nodes.retained_mode.events.access_events import (
            QueryCodecAccessRequest,
            QueryCodecAccessResultFailure,
        )

        result = engine.handle_request(
            QueryCodecAccessRequest(candidate_codecs=["h264"], direction="rewrite")  # type: ignore[arg-type]
        )

        assert isinstance(result, QueryCodecAccessResultFailure)
        details = str(result.result_details)
        assert "'rewrite'" in details or "rewrite" in details
        assert "read" in details.lower()
        assert "write" in details.lower()

    def test_container_format_threaded_through_checkpoint_attributes(self, engine: Engine) -> None:
        # A policy that only cares about codec+container pairing (e.g. hevc in
        # mp4 is denied but hevc in mkv is allowed) needs the container to
        # appear on the checkpoint attributes; the request field carries it.
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
            QueryCodecAccessResultSuccess,
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            result = engine.handle_request(
                QueryCodecAccessRequest(
                    candidate_codecs=["hevc"], direction=CodecAccessDirection.WRITE, container_format="mp4"
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert isinstance(result, QueryCodecAccessResultSuccess)
        assert seen_attributes == [{"id": "hevc", "container_format": "mp4"}]

    def test_container_format_omitted_when_none(self, engine: Engine) -> None:
        # When the caller doesn't scope the query to a container, the attribute
        # is not populated -- a policy that requires the pairing key still
        # denies deterministically (missing key), not on a synthesized default.
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
        )

        seen_attributes: list[dict[str, Any]] = []

        def record(checkpoint: object) -> None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]

        engine.event_manager.add_authorization_hook(record)
        try:
            engine.handle_request(
                QueryCodecAccessRequest(candidate_codecs=["h264"], direction=CodecAccessDirection.READ)
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_attributes == [{"id": "h264"}]

    def test_denied_verdict_carries_denial(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
            QueryCodecAccessResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        def deny_hevc(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "hevc":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="HEVC write is not in your plan."),))
            return None

        engine.event_manager.add_authorization_hook(deny_hevc)
        try:
            result = engine.handle_request(
                QueryCodecAccessRequest(
                    candidate_codecs=["h264", "hevc", "vp9"],
                    direction=CodecAccessDirection.WRITE,
                    container_format="mp4",
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny_hevc)

        assert isinstance(result, QueryCodecAccessResultSuccess)
        assert [v.codec for v in result.verdicts] == ["h264", "hevc", "vp9"]
        assert [v.denial is None for v in result.verdicts] == [True, False, True]
        # Each verdict carries the container it was queried with, so callers
        # rendering a per-container dropdown don't have to re-associate.
        assert all(v.container_format == "mp4" for v in result.verdicts)

    def test_id_attribute_parity_between_query_and_enforcement(
        self, engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A single hook keying on attributes["id"] must deny both paths for the same codec.

        Regression for the fall-open bug caught in the initial PR review: the
        enforcement checkpoint originally set only ``CONTAINER_FORMAT`` on
        ``attributes`` while the query path set ``ID``. A hook written to the
        model-access convention (`attributes["id"]`) would deny the dropdown
        but silently allow the actual read/write. Both paths must now surface
        identical facts to the hook chain.
        """
        from griptape_nodes.retained_mode.events.access_events import (
            CodecAccessDirection,
            QueryCodecAccessRequest,
            QueryCodecAccessResultSuccess,
        )
        from griptape_nodes.retained_mode.managers.artifact_providers.video.video_artifact_provider import (
            VideoArtifactProvider,
        )
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointDenial, CheckpointFailure

        # Hook keys on attributes["id"], the same convention used by every
        # model-access hook and by our own test-hook examples.
        seen_attributes: list[dict[str, Any]] = []

        def deny_hevc_by_id(checkpoint: object) -> CheckpointDenial | None:
            seen_attributes.append(dict(checkpoint.attributes))  # type: ignore[attr-defined]
            if checkpoint.attributes.get("id") == "hevc":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="hevc is not licensed."),))
            return None

        # --- Query path: QueryCodecAccessRequest ---
        engine.event_manager.add_authorization_hook(deny_hevc_by_id)
        try:
            query_result = engine.handle_request(
                QueryCodecAccessRequest(
                    candidate_codecs=["hevc"], direction=CodecAccessDirection.WRITE, container_format="mp4"
                )
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny_hevc_by_id)

        assert isinstance(query_result, QueryCodecAccessResultSuccess)
        assert query_result.verdicts[0].denial is not None
        query_attrs = seen_attributes[-1]

        # --- Enforcement path: VideoArtifactProvider.check_write_format_from_path ---
        # Monkeypatch ffprobe so we can inject a canned codec without shelling
        # out. The read-side path is functionally identical (both go through
        # ``_evaluate_codec_checkpoint``), so exercising the write side is
        # sufficient to prove the enforcement checkpoint carries ``id``.
        canned_probe = {"streams": [{"codec_type": "video", "codec_name": "hevc"}]}
        monkeypatch.setattr(VideoArtifactProvider, "_run_ffprobe", classmethod(lambda cls, source_path: canned_probe))  # noqa: ARG005

        provider = VideoArtifactProvider(registry=None)  # type: ignore[arg-type]

        seen_attributes.clear()
        engine.event_manager.add_authorization_hook(deny_hevc_by_id)
        try:
            # OSManager stages before calling this; a stand-in path is fine
            # since ffprobe is mocked.
            enforcement_denial = provider.check_write_format_from_path("/tmp/staged.mp4", "mp4")  # noqa: S108
        finally:
            engine.event_manager.remove_authorization_hook(deny_hevc_by_id)

        # The critical assertion: the enforcement path denies for the SAME
        # hook shape that the query path denies for.
        assert enforcement_denial is not None
        enforcement_attrs = seen_attributes[-1]

        # Both paths must present the codec via attributes["id"] so any hook
        # written to the model-access convention behaves identically on both.
        assert query_attrs.get("id") == "hevc"
        assert enforcement_attrs.get("id") == "hevc"
        # Enforcement also carries the container it inferred from the sniff;
        # query carries the container the caller supplied.
        assert query_attrs.get("container_format") == "mp4"
        assert enforcement_attrs.get("container_format") == "mp4"


class TestResolveChatModel:
    """`AccessManager.resolve_chat_model`: the chat sidebar's id/provider/family resolution.

    Called in-process by `AgentManager`, not through an event -- these tests go
    straight at the manager instance rather than through `engine.handle_request`.
    """

    def test_griptape_cloud_model_resolves_to_its_catalog_key(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-sonnet-5")
        assert resolved is not None
        assert resolved.model_id == "gtc_claude_sonnet_5"
        assert resolved.provider_id == "anthropic"
        assert resolved.model_families == ["Claude 5"]

    def test_griptape_cloud_model_never_resolves_to_the_griptape_cloud_provider(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="gpt-5")
        assert resolved is not None
        assert resolved.provider_id == "openai"

    def test_unresolved_griptape_cloud_model_returns_none(self) -> None:
        """No bare-id fallback: an unresolved id would carry no provider/family and escape every deny rule."""
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="not-a-real-model")
        assert resolved is None

    def test_ollama_model_gets_a_derived_id_under_its_own_provider(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="ollama", model_name="llama3.2")
        assert resolved is not None
        assert resolved.model_id == "ollama/llama3.2"
        assert resolved.provider_id == "ollama"
        assert resolved.model_families is None

    def test_ollama_model_name_containing_slashes_splits_only_at_the_first(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="ollama", model_name="hf.co/user/model:tag")
        assert resolved is not None
        assert resolved.model_id == "ollama/hf.co/user/model:tag"
        assert resolved.provider_id == "ollama"

    def test_lmstudio_model_gets_a_derived_id(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="lmstudio", model_name="some-local-model")
        assert resolved is not None
        assert resolved.model_id == "lmstudio/some-local-model"
        assert resolved.provider_id == "lmstudio"

    def test_anthropic_model_resolves_to_the_same_catalog_key_as_griptape_cloud(self) -> None:
        """An Anthropic-scoped rule gates a direct Anthropic key exactly as it gates Claude through Cloud."""
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        direct = AccessManager.resolve_chat_model(connection_id="anthropic", model_name="claude-haiku-5-5")
        via_cloud = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-haiku-5-5")
        assert direct is not None
        assert direct == via_cloud
        assert direct.provider_id == "anthropic"

    def test_anthropic_snapshot_id_resolves_to_its_alias_entry(self) -> None:
        """The Models API lists dated snapshots; a family or model-id rule must still gate them."""
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        snapshot = AccessManager.resolve_chat_model(connection_id="anthropic", model_name="claude-haiku-4-5-20251001")
        alias = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-haiku-4-5")
        assert snapshot is not None
        assert snapshot == alias
        assert snapshot.model_families == ["Claude 4"]

    def test_anthropic_snapshot_resolves_through_a_renamed_catalog_entry(self) -> None:
        """Sonnet 4.5's catalog name is `claude-4-5-sonnet`, not the API alias `claude-sonnet-4-5`."""
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        snapshot = AccessManager.resolve_chat_model(connection_id="anthropic", model_name="claude-sonnet-4-5-20250929")
        catalog = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-4-5-sonnet")
        assert snapshot is not None
        assert snapshot == catalog

    def test_every_anthropic_catalog_name_is_an_api_alias_or_mapped(self) -> None:
        """A catalog name outside Anthropic's `claude-<tier>-<version>` scheme needs an alias entry."""
        from griptape_nodes.drivers.cloud_models import ENGINE_MODEL_CATALOG
        from griptape_nodes.retained_mode.managers.access_manager import ANTHROPIC_ALIAS_TO_CATALOG_NAME

        api_alias = re.compile(r"^claude-(opus|sonnet|haiku)-\d+(-\d+)?$")
        mapped = set(ANTHROPIC_ALIAS_TO_CATALOG_NAME.values())
        names = [model.provider_model_id for model in ENGINE_MODEL_CATALOG.providers["anthropic"].models.values()]
        unmapped = [name for name in names if name and not api_alias.match(name) and name not in mapped]
        assert unmapped == []

    def test_anthropic_model_outside_the_catalog_gets_a_derived_id(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="anthropic", model_name="claude-3-haiku-20240307")
        assert resolved is not None
        assert resolved.model_id == "anthropic/claude-3-haiku-20240307"
        assert resolved.provider_id == "anthropic"
        assert resolved.model_families is None

    def test_anthropic_connection_never_resolves_to_another_vendors_entry(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="anthropic", model_name="gpt-5")
        assert resolved is not None
        assert resolved.model_id == "anthropic/gpt-5"
        assert resolved.provider_id == "anthropic"

    def test_custom_connection_maps_to_custom_endpoint_provider(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="custom", model_name="my-endpoint-model")
        assert resolved is not None
        assert resolved.model_id == "custom_endpoint/my-endpoint-model"
        assert resolved.provider_id == "custom_endpoint"
        assert resolved.model_families is None

    def test_deprecated_prompt_name_resolves_to_its_own_catalog_entry(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-sonnet-4-6")
        assert resolved is not None
        assert resolved.model_id == "gtc_claude_sonnet_4_6"
        assert resolved.provider_id == "anthropic"

    def test_deprecated_image_name_resolves_to_its_own_catalog_entry(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        resolved = AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="dall-e-3")
        assert resolved is not None
        assert resolved.model_id == "openai_dall_e_3"
        assert resolved.provider_id == "openai"

    def test_deprecated_name_with_no_catalog_key_is_unresolved(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import AccessManager

        assert AccessManager.resolve_chat_model(connection_id="griptape_cloud", model_name="claude-3-7-sonnet") is None


class TestChatModelDenial:
    """`AccessManager.chat_model_denial`: the chat sidebar's `OfferModel` / `InvokeModel` refusal."""

    def test_no_hook_is_allowed(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointAction

        manager = engine.access_manager
        for action in (CheckpointAction.OFFER_MODEL, CheckpointAction.INVOKE_MODEL):
            assert (
                manager.chat_model_denial(action=action, connection_id="griptape_cloud", model_name="claude-sonnet-5")
                is None
            )

    def test_node_rule_also_denies_the_same_chat_model(self, engine: Engine) -> None:
        """A rule written against the node catalog key also gates the chat model sharing that key."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )

        def deny(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(deny)
        try:
            denial_message = manager.chat_model_denial(
                action=CheckpointAction.OFFER_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-5"
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny)

        assert denial_message == "model 'claude-sonnet-5' is not permitted: Sonnet is not in your plan."

    def test_provider_rule_denies_an_ollama_model(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )

        def deny_ollama(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("provider_id") == "ollama":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Local models are off."),))
            return None

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(deny_ollama)
        try:
            denial_message = manager.chat_model_denial(
                action=CheckpointAction.INVOKE_MODEL, connection_id="ollama", model_name="llama3.2"
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny_ollama)

        assert denial_message is not None

    def test_offer_model_action_reaches_the_hook(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointAction

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(record)
        try:
            manager.chat_model_denial(
                action=CheckpointAction.OFFER_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-5"
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_actions == ["OfferModel"]

    def test_invoke_model_action_reaches_the_hook(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointAction

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(record)
        try:
            manager.chat_model_denial(
                action=CheckpointAction.INVOKE_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-5"
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert seen_actions == ["InvokeModel"]

    def test_unresolved_griptape_cloud_model_is_refused_and_never_asked_of_policy(self, engine: Engine) -> None:
        """An unknown model is refused outright; it is never offered/invoked and the hook is never consulted."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointAction

        seen_actions: list[str] = []

        def record(checkpoint: object) -> None:
            seen_actions.append(checkpoint.action)  # type: ignore[attr-defined]

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(record)
        try:
            denial_message = manager.chat_model_denial(
                action=CheckpointAction.OFFER_MODEL, connection_id="griptape_cloud", model_name="not-a-real-model"
            )
        finally:
            engine.event_manager.remove_authorization_hook(record)

        assert denial_message == "'not-a-real-model' is not a Griptape Cloud catalog model."
        assert seen_actions == []

    def test_deprecated_name_with_no_hook_is_allowed(self, engine: Engine) -> None:
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import CheckpointAction

        manager = engine.access_manager
        denial_message = manager.chat_model_denial(
            action=CheckpointAction.OFFER_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-4-6"
        )
        assert denial_message is None

    def test_rule_on_the_deprecated_models_own_key_denies_it(self, engine: Engine) -> None:
        """A rule on `gtc_claude_sonnet_4_6` denies a run that sends `claude-sonnet-4-6`."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )

        def deny_sonnet_4_6(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_4_6":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet is not in your plan."),))
            return None

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(deny_sonnet_4_6)
        try:
            denial_message = manager.chat_model_denial(
                action=CheckpointAction.OFFER_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-4-6"
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny_sonnet_4_6)

        assert denial_message == "model 'claude-sonnet-4-6' is not permitted: Sonnet is not in your plan."

    def test_rule_on_the_replacements_key_does_not_deny_the_deprecated_name(self, engine: Engine) -> None:
        """The deprecated name runs as itself, so its replacement's rule doesn't apply to it."""
        from griptape_nodes.retained_mode.managers.authorization_checkpoint import (
            CheckpointAction,
            CheckpointDenial,
            CheckpointFailure,
        )

        def deny_sonnet_5(checkpoint: object) -> CheckpointDenial | None:
            if checkpoint.attributes.get("id") == "gtc_claude_sonnet_5":  # type: ignore[attr-defined]
                return CheckpointDenial(failures=(CheckpointFailure(detail="Sonnet 5 is not in your plan."),))
            return None

        manager = engine.access_manager
        engine.event_manager.add_authorization_hook(deny_sonnet_5)
        try:
            denial_message = manager.chat_model_denial(
                action=CheckpointAction.INVOKE_MODEL, connection_id="griptape_cloud", model_name="claude-sonnet-4-6"
            )
        finally:
            engine.event_manager.remove_authorization_hook(deny_sonnet_5)

        assert denial_message is None


class TestDerivedModelId:
    """`build_derived_model_id`: the `<provider>/<model>` id format."""

    def test_joins_provider_and_model(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import build_derived_model_id

        assert build_derived_model_id("ollama", "llama3.2") == "ollama/llama3.2"

    def test_model_half_may_contain_slashes(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import build_derived_model_id

        assert build_derived_model_id("ollama", "hf.co/user/model:tag") == "ollama/hf.co/user/model:tag"

    def test_provider_id_may_not_contain_a_slash(self) -> None:
        from griptape_nodes.retained_mode.managers.access_manager import build_derived_model_id

        with pytest.raises(ValueError, match="/"):
            build_derived_model_id("not/allowed", "model")
