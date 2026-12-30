"""L2 v0.2 record shapes only. Callers supply identities, evidence and decisions."""

from dataclasses import asdict, dataclass


def require(condition, message):
    if not condition:
        raise ValueError(message)


def filled(value):
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Location:
    document_id: str
    locator: str  # lossless L1 locator, including occurrence

    def __post_init__(self):
        require(filled(self.document_id) and filled(self.locator), "document location")


@dataclass(frozen=True)
class InputRef:
    source_id: str
    schema_version: str
    mapping_version: str
    listing_id: str
    revision: str  # exact input snapshot, independent of mapping version
    locations: tuple[Location, ...]

    def __post_init__(self):
        require(
            all(
                map(
                    filled,
                    (
                        self.source_id,
                        self.schema_version,
                        self.mapping_version,
                        self.listing_id,
                        self.revision,
                    ),
                )
            ),
            "input identity",
        )
        require(
            isinstance(self.locations, tuple)
            and self.locations
            and all(isinstance(loc, Location) for loc in self.locations),
            "input locations",
        )


@dataclass(frozen=True)
class Ref:
    """Typed local ID within one input. Held links carry their L1 hold IDs."""

    input_ref: InputRef
    kind: str
    key: str
    location: Location | None = None
    hold_ids: tuple[str, ...] = ()

    def __post_init__(self):
        require(isinstance(self.input_ref, InputRef) and filled(self.key), "reference")
        require(
            self.kind
            in (
                "context",
                "relation",
                "evidence",
                "hold",
                "candidate",
                "item",
                "decision",
                "listing",
                "document",
            ),
            "reference kind",
        )
        if self.kind == "evidence" or self.location is not None:
            require(self.location in self.input_ref.locations, "evidence location")
        require(isinstance(self.hold_ids, tuple) and all(map(filled, self.hold_ids)), "hold IDs")


REASONS = {
    "confirmed": frozenset(
        """
        single_sales_item_confirmed sales_model_confirmed multiple_sales_items_confirmed
        registered_configuration_confirmed existing_item_matched repeated_observation_confirmed
        option_assignment_confirmed spec_assignment_confirmed shared_spec_confirmed
    """.split()
    ),
    "held": frozenset(
        """
        missing_evidence listing_mismatch registration_unconfirmed ambiguous_model
        ambiguous_scope row_assignment_uncertain conflicting_evidence ambiguous_missing_value
        inherited_hold item_identity_uncertain item_count_uncertain dependency_unconfirmed
    """.split()
    ),
    "excluded": frozenset(
        """
        additional_product related_product comparison_model reference_model component_only
        compatibility_target template_placeholder not_applicable_to_item
    """.split()
    ),
}

TYPES = frozenset(
    """
    sales_target sales_model item_cardinality item_identity registered_configuration
    option_assignment spec_assignment spec_scope component_scope purchase_availability
""".split()
)


@dataclass(frozen=True)
class Decision:
    decision_id: str
    input_ref: InputRef
    listing_item_id: str | None
    candidate_ref: Ref | None
    decision_type: str
    target_refs: tuple[Ref, ...]
    decision_result: str  # actual relationship, unresolved question or exclusion scope
    evidence_refs: tuple[Ref, ...]
    status: str
    reason_code: str
    reason_codes: tuple[str, ...]
    conflict_refs: tuple[Ref, ...]
    inherited_hold_refs: tuple[Ref, ...]
    dependency_refs: tuple[Ref, ...]
    purchase_availability: str | None = None
    contract_version: str = "v0.2"
    pre_quote_recommendation_allowed: bool = False

    def __post_init__(self):
        require(isinstance(self.input_ref, InputRef), "input_ref")
        require(self.contract_version == "v0.2", "contract_version")
        require(self.pre_quote_recommendation_allowed is False, "recommendation restriction")
        require(filled(self.decision_id) and filled(self.decision_result), "decision content")
        require(self.decision_type in TYPES and self.status in REASONS, "type or status")
        require(
            isinstance(self.reason_codes, tuple)
            and self.reason_code in self.reason_codes
            and set(self.reason_codes) <= REASONS[self.status],
            "reason codes",
        )
        require(
            self.purchase_availability in (None, "available", "unavailable", "unknown")
            and (
                self.decision_type != "purchase_availability"
                or self.purchase_availability is not None
            ),
            "purchase availability",
        )

        def check(refs, kinds=None):
            require(
                isinstance(refs, tuple)
                and all(
                    isinstance(r, Ref)
                    and r.input_ref == self.input_ref
                    and (kinds is None or r.kind in kinds)
                    for r in refs
                ),
                "reference scope or kind",
            )

        check(self.target_refs)
        check(self.evidence_refs, ("evidence",))
        check(self.conflict_refs, ("evidence",))
        check(self.inherited_hold_refs, ("hold",))
        check(self.dependency_refs, ("relation", "decision", "item", "hold"))
        require(self.target_refs, "missing target")
        require(self.status == "held" or self.evidence_refs, "missing evidence")
        if self.candidate_ref is not None:
            check((self.candidate_ref,), ("candidate",))
        if self.listing_item_id is None:
            if self.decision_type != "item_cardinality":
                require(
                    self.candidate_ref is not None and self.status != "confirmed",
                    "unresolved candidate or missing confirmed item",
                )
        else:
            require(filled(self.listing_item_id), "listing_item_id")

        holds = {r.key for r in self.inherited_hold_refs}
        linked = self.target_refs + self.dependency_refs
        if self.candidate_ref is not None:
            linked += (self.candidate_ref,)
        required = {h for r in linked for h in r.hold_ids}
        required.update(r.key for r in linked if r.kind == "hold")
        require(required <= holds, "missing inherited hold")
        require(bool(holds) == ("inherited_hold" in self.reason_codes), "hold references")
        if holds:
            require(
                self.status == "held"
                and self.reason_code == "inherited_hold"
                and self.dependency_refs,
                "inherited hold must remain primary and linked",
            )

    def to_record(self):
        """Project chapter 6 fields from the single authoritative input scope."""
        record = asdict(self)
        for key in ("source_id", "schema_version", "mapping_version", "listing_id"):
            record[key] = record["input_ref"][key]
        return record


@dataclass(frozen=True)
class NewItem:
    """Chapter 6.6 projection. Never writes to L1 listing_items."""

    decision: Decision
    product_id: str | None = None

    def __post_init__(self):
        d = self.decision
        require(
            d.status == "confirmed"
            and d.listing_item_id is not None
            and d.decision_type in ("sales_target", "sales_model", "registered_configuration")
            and d.reason_code
            in (
                "single_sales_item_confirmed",
                "sales_model_confirmed",
                "registered_configuration_confirmed",
            ),
            "new item decision",
        )

    def to_record(self):
        record = self.decision.to_record()
        return {
            key: record[key]
            for key in (
                "source_id",
                "input_ref",
                "listing_id",
                "listing_item_id",
                "candidate_ref",
                "decision_id",
                "evidence_refs",
                "contract_version",
            )
        } | {"product_id": self.product_id}
