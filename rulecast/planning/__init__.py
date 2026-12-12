"""Candidate preparation and CP-SAT model construction."""

from .compiler import RuleCompilationError, compile_rules
from .engine import (
    CandidatePreparation,
    RuleSelectionError,
    SelectedRule,
    build_candidate_model,
    calculate_candidate,
    select_rule_set,
    prepare_resolved_rules,
    ResolutionPreparation,
)

__all__ = [
    "CandidatePreparation", "RuleSelectionError", "SelectedRule",
    "RuleCompilationError", "build_candidate_model", "compile_rules",
    "calculate_candidate", "select_rule_set",
    "prepare_resolved_rules", "ResolutionPreparation",
]

from .data import PreparedData, DataPreparationError, load_snapshot, prepare_data

__all__ += ["PreparedData", "DataPreparationError", "load_snapshot", "prepare_data"]
