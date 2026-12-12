"""Candidate rule preparation."""

from .engine import (
    CandidatePreparation,
    RuleSelectionError,
    SelectedRule,
    calculate_candidate,
    select_rule_set,
    prepare_resolved_rules,
    ResolutionPreparation,
)

__all__ = [
    "CandidatePreparation", "RuleSelectionError", "SelectedRule",
    "calculate_candidate", "select_rule_set",
    "prepare_resolved_rules", "ResolutionPreparation",
]

from .data import PreparedData, DataPreparationError, load_snapshot, prepare_data

__all__ += ["PreparedData", "DataPreparationError", "load_snapshot", "prepare_data"]
