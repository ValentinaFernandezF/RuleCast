"""Versioned storage of internal resolver results; separate from the OpenAI schema."""

from dataclasses import asdict, fields
import json
import re

from .models import ResolvedRule

STORAGE_VERSION = 1


def _validate_rule(payload: dict) -> None:
    if not isinstance(payload, dict) or set(payload) != {f.name for f in fields(ResolvedRule)}:
        raise ValueError("Stored resolved rule has missing or unknown fields.")
    for name in ("draft_key", "family", "summary"):
        if not isinstance(payload[name], str) or not payload[name]:
            raise ValueError(f"Stored resolved rule has an invalid {name}.")
    scope = payload["scope_ids"]
    if not isinstance(scope, dict) or set(scope) != {"products", "suppliers", "warehouses"}:
        raise ValueError("Stored resolved rule has an invalid scope.")
    for values in [*scope.values(), payload["weeks"]]:
        if (not isinstance(values, list) or not values
                or any(type(value) is not int or value < 1 for value in values)):
            raise ValueError("Stored resolved rule IDs and weeks must be positive integer lists.")
    if (not isinstance(payload["checks"], list) or not payload["checks"]
            or any(not isinstance(check, dict) or not isinstance(check.get("type"), str)
                   for check in payload["checks"])):
        raise ValueError("Stored resolved rule has invalid requirements.")
    for name in ("applied_defaults", "source_refs"):
        if not isinstance(payload[name], list) or any(not isinstance(v, str) for v in payload[name]):
            raise ValueError(f"Stored resolved rule has an invalid {name}.")
    if not isinstance(payload["draft_rule"], dict):
        raise ValueError("Stored resolved rule has an invalid draft.")
    fingerprint = payload["catalog_fingerprint"]
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("Stored resolved rule needs a catalog fingerprint.")
    if type(payload["resolver_version"]) is not int or payload["resolver_version"] < 1:
        raise ValueError("Stored resolved rule has an invalid resolver version.")


def dump_resolved_rule(rule: ResolvedRule) -> str:
    """Detach and validate before persisting, including rejecting non-finite numbers."""
    if not isinstance(rule, ResolvedRule):
        raise TypeError("RuleStore requires complete ResolvedRule objects, not partial drafts.")
    encoded = json.dumps({"storage_version": STORAGE_VERSION, "rule": asdict(rule)},
                         sort_keys=True, separators=(",", ":"), allow_nan=False)
    load_resolved_rule(encoded)
    return encoded


def load_resolved_rule(encoded: str) -> ResolvedRule:
    """Restore tuples and metadata; reject a malformed/unknown storage envelope."""
    envelope = json.loads(encoded)
    # Also catches non-finite values accepted by Python's JSON decoder.
    json.dumps(envelope, allow_nan=False)
    if (not isinstance(envelope, dict) or set(envelope) != {"storage_version", "rule"}
            or type(envelope["storage_version"]) is not int
            or envelope["storage_version"] != STORAGE_VERSION):
        raise ValueError("Unsupported resolved-rule storage format.")
    payload = envelope["rule"]
    _validate_rule(payload)
    for name in ("weeks", "checks", "applied_defaults", "source_refs"):
        payload[name] = tuple(payload[name])
    return ResolvedRule(**payload)
