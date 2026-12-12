"""Select business rules for a candidate calculation."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Iterable, Literal

from rulecast.resolver.models import Removal, Resolution, ResolvedRule
from rulecast.store.rules import ACTIVE, StoredRule
from rulecast.resolver import Catalog, resolve_rule
from rulecast.resolver.catalog import planner
from rulecast.resolver.models import Problem

from .compiler import compile_rules


class RuleSelectionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SelectedRule:
    rule_id: str | None
    origin: Literal["active", "proposed"]
    draft_rule: dict
    summary: str
    resolved_rule: ResolvedRule | None

    @property
    def selection_key(self) -> str:
        if self.origin == "active":
            return f"active:{self.rule_id}"
        return f"proposed:{self.draft_rule['draft_key']}"


@dataclass(frozen=True)
class CandidatePreparation:
    """Captured inputs and selected rules, without purchase orders."""

    snapshot: object
    rules: tuple[SelectedRule, ...]
    removed_rule_ids: tuple[str, ...]
    stage: Literal["rules_selected", "rules_resolved", "data_prepared"] = field(default="rules_selected", kw_only=True)
    problems: tuple[Problem, ...] = ()
    refreshes: dict[str, ResolvedRule] = field(default_factory=dict)
    prepared_data: planner.Data | None = None
    effective_catalog: Catalog | None = None


@dataclass(frozen=True)
class ResolutionPreparation:
    rules: tuple[SelectedRule, ...]
    problems: tuple[Problem, ...]
    refreshes: dict[str, ResolvedRule]

    @property
    def ok(self) -> bool:
        return not self.problems


def prepare_resolved_rules(selected_rules: Iterable[SelectedRule], catalog: Catalog) -> ResolutionPreparation:
    fingerprint = catalog.fingerprint()
    prepared, problems, refreshes = [], [], {}
    keys = set()
    for selected in deepcopy(tuple(selected_rules)):
        if not isinstance(selected, SelectedRule) or selected.selection_key in keys:
            raise RuleSelectionError("invalid_selection", "Supply selected rules with unique selection keys.")
        keys.add(selected.selection_key)
        _validate_rule(selected.draft_rule, selected.summary, selected.resolved_rule, selected.selection_key)
        resolved = selected.resolved_rule
        if resolved is None or not resolved.is_current(fingerprint):
            refreshed, issues = resolve_rule(selected.draft_rule, catalog, catalog_fingerprint=fingerprint)
            if issues:
                if selected.origin == "active":
                    issues = tuple(replace(p, message=f"Active rule {selected.rule_id}: {p.message}",
                                           affected=(*p.affected, selected.rule_id)) for p in issues)
                problems.extend(issues)
                continue
            if (resolved is not None and selected.origin == "active"
                    and refreshed.scope_ids != resolved.scope_ids):
                problems.append(Problem("scope_changed", "question",
                                        f"The selected entities of rule {selected.rule_id} changed. Confirm its scope.",
                                        selected.draft_rule["draft_key"]))
                continue
            resolved = refreshed
            if selected.origin == "active":
                refreshes[selected.rule_id] = resolved
        prepared.append(replace(selected, resolved_rule=resolved, summary=resolved.summary))
    if problems:
        return ResolutionPreparation((), tuple(problems), {})
    return ResolutionPreparation(tuple(prepared), (), refreshes)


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
    if not change.adds and not change.removes and not change.confirmed_facts:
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
    """Return detached active rules minus removals, followed by proposed additions."""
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
    """Copy the supplied snapshot and select rules; the caller owns snapshot consistency."""
    if snapshot is None:
        raise RuleSelectionError("missing_snapshot", "Supply the captured data for this calculation.")
    active_rules = tuple(active_rules)
    if (isinstance(snapshot, dict) and "active_rules" in snapshot
            and tuple(snapshot["active_rules"]) != active_rules):
        raise RuleSelectionError("snapshot_mismatch", "Use the active rules captured in the supplied snapshot.")
    rules = select_rule_set(active_rules, proposed_change)
    try:
        captured_snapshot = deepcopy(snapshot)
    except (TypeError, ValueError) as error:
        raise RuleSelectionError("invalid_snapshot", "Supply copyable snapshot data, not a live resource.") from error
    removed_ids = tuple(removal.rule_id for removal in proposed_change.removes) if proposed_change else ()
    if isinstance(captured_snapshot, dict) and "catalog" in captured_snapshot:
        if proposed_change and proposed_change.confirmed_facts:
            captured_snapshot["confirmed_facts"] = list(captured_snapshot.get("confirmed_facts", ())) + list(proposed_change.confirmed_facts)
        prepared = prepare_resolved_rules(
            [r for r in rules if r.draft_rule.get("kind") == "data_change"],
            Catalog.from_snapshot(captured_snapshot["catalog"]))
        if prepared.problems:
            return CandidatePreparation(captured_snapshot, (), removed_ids, stage="rules_resolved",
                                        problems=prepared.problems)
        from .data import prepare_data, DataPreparationError
        try:
            values = prepare_data(captured_snapshot, prepared.rules, captured_snapshot.get("confirmed_facts", ()))
        except DataPreparationError as error:
            return CandidatePreparation(captured_snapshot, (), removed_ids, stage="rules_resolved",
                                        problems=(Problem("invalid_data_change", "question", str(error)),))
        effective = prepare_resolved_rules(rules, values.catalog)
        return CandidatePreparation(captured_snapshot, effective.rules, removed_ids, stage="data_prepared",
                                    problems=effective.problems,
                                    refreshes=effective.refreshes if effective.ok else {},
                                    prepared_data=values.data if effective.ok else None,
                                    effective_catalog=values.catalog)
    return CandidatePreparation(captured_snapshot, rules, removed_ids)


def build_candidate_model(candidate: CandidatePreparation) -> planner.Model:
    """Build and compile a fresh CP-SAT model from a successful preparation."""
    if candidate.problems:
        raise RuleSelectionError("candidate_has_problems", "Resolve the candidate's problems before building its model.")
    if candidate.prepared_data is None:
        raise RuleSelectionError("missing_prepared_data", "Prepare the candidate from a catalog snapshot first.")
    model = planner.build_model(candidate.prepared_data)
    compile_rules(model, candidate.rules, candidate.prepared_data)
    return model
