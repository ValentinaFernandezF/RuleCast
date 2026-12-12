"""Step 1: select rules for a candidate without approving or solving anything.

The caller supplies active rules and a captured snapshot. Database reads,
snapshot consistency, resolution refresh, compilation, and solving belong to
later integration steps. This module performs no database or network calls.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Iterable, Literal

from rulecast.resolver.models import Removal, Resolution, ResolvedRule
from rulecast.store.rules import ACTIVE, StoredRule


class RuleSelectionError(ValueError):
    """The supplied rules/change cannot safely describe a candidate rule set."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SelectedRule:
    """One detached rule; proposed additions have no permanent Rule Store ID yet."""

    rule_id: str | None
    origin: Literal["active", "proposed"]
    draft_rule: dict
    summary: str
    resolved_rule: ResolvedRule | None

    @property
    def selection_key(self) -> str:
        """Namespaced keys avoid collisions between separate messages' draft keys."""
        if self.origin == "active":
            return f"active:{self.rule_id}"
        return f"proposed:{self.draft_rule['draft_key']}"


@dataclass(frozen=True)
class CandidatePreparation:
    """Step-1 output, NOT a purchase plan or a claim of planning feasibility.

    Snapshot and rules are copied from the caller. Nested dictionaries remain
    normal Python data; mutating this result does not mutate the caller's data.
    """

    snapshot: object
    rules: tuple[SelectedRule, ...]
    removed_rule_ids: tuple[str, ...]
    stage: Literal["rules_selected"] = field(default="rules_selected", init=False)


def _validate_rule(draft: dict, summary: str, resolved: ResolvedRule | None, label: str) -> None:
    if (not isinstance(draft, dict) or not isinstance(draft.get("draft_key"), str)
            or not draft["draft_key"].strip() or not isinstance(summary, str)):
        raise RuleSelectionError("invalid_rule", f"{label} needs a draft key, draft, and summary.")
    if resolved is not None:
        if not isinstance(resolved, ResolvedRule):
            raise RuleSelectionError("invalid_rule", f"{label} has an invalid resolved result.")
        if (resolved.draft_rule != draft or resolved.draft_key != draft["draft_key"]
                or resolved.summary != summary):
            raise RuleSelectionError("inconsistent_rule", f"{label} has inconsistent draft/resolution data.")


def _active_by_id(active_rules: tuple[StoredRule, ...]) -> dict[str, StoredRule]:
    active = {}
    for rule in active_rules:
        if (not isinstance(rule, StoredRule) or rule.status != ACTIVE
                or not isinstance(rule.rule_id, str) or not rule.rule_id.strip()
                or rule.rule_id != rule.rule_id.strip()):
            raise RuleSelectionError("invalid_active_rule", "Supply only active StoredRule objects with valid IDs.")
        if rule.rule_id in active:
            raise RuleSelectionError("duplicate_active_rule", f"Active rule ID {rule.rule_id} appears twice.")
        _validate_rule(rule.draft_rule, rule.summary, rule.resolved_rule, f"Rule {rule.rule_id}")
        active[rule.rule_id] = rule
    return active


def _validate_change(change: Resolution | None, active: dict[str, StoredRule]) -> tuple[str, ...]:
    if change is None:
        return ()
    if not isinstance(change, Resolution):
        raise RuleSelectionError("invalid_proposal", "Supply a resolver Resolution as the proposed change.")
    if change.problems:
        raise RuleSelectionError("unresolved_proposal", "The proposed change still has unresolved problems.")
    if not change.adds and not change.removes:
        raise RuleSelectionError("empty_proposal", "A proposed change needs additions or removals.")

    removed = []
    for removal in change.removes:
        if not isinstance(removal, Removal) or not isinstance(removal.rule_id, str):
            raise RuleSelectionError("invalid_removal", "Every removal must identify a resolved active rule.")
        if removal.rule_id not in active:
            raise RuleSelectionError("unknown_removal_target", f"Rule {removal.rule_id} is no longer active.")
        if removal.rule_id in removed:
            raise RuleSelectionError("duplicate_removal_target", f"Rule {removal.rule_id} is removed twice.")
        removed.append(removal.rule_id)

    keys = set()
    for rule in change.adds:
        if not isinstance(rule, ResolvedRule):
            raise RuleSelectionError("invalid_addition", "Every addition must be a complete ResolvedRule.")
        _validate_rule(rule.draft_rule, rule.summary, rule, "Proposed rule")
        if rule.draft_key in keys:
            raise RuleSelectionError("duplicate_draft_key", f"Proposed draft key {rule.draft_key} appears twice.")
        keys.add(rule.draft_key)
    return tuple(removed)


def select_rule_set(
    active_rules: Iterable[StoredRule], proposed_change: Resolution | None = None,
) -> tuple[SelectedRule, ...]:
    """Active minus explicit removals, plus additions; preserve input order.

    Existing draft keys may repeat across different approved messages. Only
    proposed additions must have unique draft keys within this one proposal.
    Legacy or outdated saved resolutions are retained for Step 2 to refresh.
    No rule is dropped merely because another one looks redundant or stricter.
    """
    active = _active_by_id(tuple(active_rules))
    removed = set(_validate_change(proposed_change, active))
    selected = [SelectedRule(rule.rule_id, "active", rule.draft_rule, rule.summary, rule.resolved_rule)
                for rule in active.values() if rule.rule_id not in removed]
    if proposed_change is not None:
        selected.extend(SelectedRule(None, "proposed", rule.draft_rule, rule.summary, rule)
                        for rule in proposed_change.adds)
    return deepcopy(tuple(selected))


def calculate_candidate(
    snapshot: object, active_rules: Iterable[StoredRule], proposed_change: Resolution | None = None,
) -> CandidatePreparation:
    """Prepare Step 1 only; there are intentionally no orders or feasibility flag.

    Snapshot is opaque at this stage: its loader/schema is future work. The
    caller must capture it and the active rules consistently. This function
    detaches it, but cannot independently detect a database reset or data change.
    """
    if snapshot is None:
        raise RuleSelectionError("missing_snapshot", "Supply the captured data for this calculation.")
    rules = select_rule_set(active_rules, proposed_change)
    try:
        captured_snapshot = deepcopy(snapshot)
    except (TypeError, ValueError) as error:
        raise RuleSelectionError("invalid_snapshot", "Supply copyable snapshot data, not a live resource.") from error
    removed_ids = tuple(removal.rule_id for removal in proposed_change.removes) if proposed_change else ()
    return CandidatePreparation(captured_snapshot, rules, removed_ids)
