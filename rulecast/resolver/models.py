"""Result types of the resolver."""

from dataclasses import asdict, dataclass, field

QUESTION, DATA_GAP, DECLINE = "question", "data_gap", "decline"
# Bump when resolution semantics or the meaning of catalog fingerprint inputs change.
RESOLVER_VERSION = 3

REPLY_TYPES = {
    "invalid_draft": QUESTION,
    "model_unresolved": QUESTION,
    "unsupported_rule": DECLINE,
    "name_not_found": QUESTION,
    "empty_scope": QUESTION,
    "week_out_of_range": QUESTION,
    "no_effect_in_weeks": QUESTION,
    "target_not_found": QUESTION,
    "target_ambiguous": QUESTION,
    "data_missing": DATA_GAP,
    "data_implausible": DATA_GAP,
    "impossible_rule": DECLINE,
    "rule_conflict": QUESTION,
    "quantifier_missing": QUESTION,
    "undefined_measure": QUESTION,
    "arrival_weeks": QUESTION,
    "no_plan": DECLINE,
    "plan_check_failed": DECLINE,
}


def rule_intent(draft: dict) -> dict:
    """Keep the original business meaning while dropping per-message bookkeeping."""
    return {key: value for key, value in draft.items() if key not in ("draft_key", "source_refs")}


@dataclass(frozen=True)
class Problem:
    code: str
    reply_type: str
    message: str
    draft_key: str | None = None
    field: str = ""
    entity: dict | None = None
    value: object = None
    candidates: tuple[str, ...] = ()
    source_refs: tuple[str, ...] = ()
    affected: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedRule:
    draft_key: str
    family: str
    summary: str
    scope_ids: dict
    weeks: tuple[int, ...]
    checks: tuple[dict, ...]
    applied_defaults: tuple[str, ...]
    source_refs: tuple[str, ...]
    draft_rule: dict
    catalog_fingerprint: str | None = None
    resolver_version: int = RESOLVER_VERSION

    def is_current(self, catalog_fingerprint: str) -> bool:
        """Check reusable resolution inputs; this does not prove plan feasibility."""
        return (self.catalog_fingerprint is not None
                and self.catalog_fingerprint == catalog_fingerprint
                and self.resolver_version == RESOLVER_VERSION)


@dataclass(frozen=True)
class Removal:
    rule_id: str
    matched_by: str
    summary: str


@dataclass(frozen=True)
class Resolution:
    adds: tuple[ResolvedRule, ...] = ()
    removes: tuple[Removal, ...] = ()
    problems: tuple[Problem, ...] = ()
    confirmed_facts: tuple[dict, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Context:
    """Collects the problems of one rule or one message."""

    catalog: object
    draft_key: str | None = None
    source_refs: tuple[str, ...] = ()
    problems: list[Problem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # README rules applied while translating, for applied_defaults

    def fail(self, code: str, message: str, field: str = "", **extra) -> None:
        self.problems.append(Problem(
            code, extra.pop("reply_type", REPLY_TYPES[code]), message, self.draft_key, field,
            source_refs=self.source_refs, **extra))
