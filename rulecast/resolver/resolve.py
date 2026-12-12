"""Draft -> Resolution: sanity checks, replace/remove targets, rules -> checks."""

import re

from .families import find_family
from .models import DATA_GAP, DECLINE, QUESTION, Context, Removal, Resolution, ResolvedRule
from .translate import resolve_scope, resolve_weeks


# Sanity: draft-level checks that strict structured outputs cannot enforce (contracts/README.md:125).

def _refs(item: dict) -> list[str]:
    return list(item.get("source_refs", ()))


def check_draft(draft: dict, ctx: Context, evidence_ids=None) -> None:
    operations, facts, unresolved = draft["operations"], draft["data_facts"], draft["unresolved"]
    if not operations and not facts and not unresolved:
        ctx.fail("invalid_draft", "I did not understand the message: it contains no rule.", "operations")
    keys, refs = [], []
    for index, operation in enumerate(operations):
        path, action = f"operations[{index}]", operation["action"]
        refs += _refs(operation)
        if action in ("add", "replace") and not operation["rules"]:
            ctx.fail("invalid_draft", f"I did not understand the message: '{action}' has no rule.", f"{path}.rules")
        if action in ("replace", "remove") and not operation["targets"]:
            ctx.fail("invalid_draft", f"I did not understand the message: '{action}' names no rule to change.",
                     f"{path}.targets")
        for rule in operation.get("rules", ()):
            keys.append(rule["draft_key"])
            refs += _refs(rule)
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        ctx.fail("invalid_draft", f"I did not understand the message: two rules are both called '{key}'.",
                 "draft_key", value=key)
    if evidence_ids is not None:
        for ref in sorted(set(refs) - set(evidence_ids)):
            ctx.fail("invalid_draft", f"I did not understand the message: it refers to unknown evidence '{ref}'.",
                     "source_refs", value=ref)
    for index, fact in enumerate(facts):
        from .data_changes import resolve_fact
        try:
            resolve_fact(fact, ctx.catalog)
        except ValueError as error:
            ctx.fail("invalid_draft", str(error), f"data_facts[{index}]")
        if evidence_ids is not None and set(fact.get("source_refs", ())) - set(evidence_ids):
            ctx.fail("invalid_draft", "Unknown fact evidence reference.", "source_refs")
    for index, item in enumerate(unresolved):
        if item["question"] is None:
            reply = DECLINE
        else:
            reply = DATA_GAP if item["kind"] == "missing_information" else QUESTION
        entity = item["entities"][0] if item["entities"] else None
        ctx.fail("model_unresolved", item["question"] or item["description"], item["field"] or f"unresolved[{index}]",
                 reply_type=reply, value=item["kind"],
                 entity={"type": entity["entity_type"], "name": entity["name"]} if entity else None)


# Targets: replace/remove targets -> ids of active rules.

def _mentions(description: str, catalog) -> list[tuple[str, frozenset[int]]]:
    def named(name: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(' '.join(name.split()))}(?!\w)", description, re.IGNORECASE) is not None

    found = [("products", frozenset({pid})) for pid, row in catalog.products.items() if named(row["name"])]
    for category in sorted({row["category"] for row in catalog.products.values()}):
        if named(category):
            found.append(("products", frozenset(p for p, r in catalog.products.items() if r["category"] == category)))
    found += [("suppliers", frozenset({sid})) for sid, row in catalog.suppliers.items() if named(row["name"])]
    found += [("warehouses", frozenset({wid})) for wid, row in catalog.warehouses.items() if named(row["name"])]
    return found


def _scope_ids(rule, catalog) -> dict | None:
    return resolve_scope(rule.draft_rule["scope"], Context(catalog))


def resolve_targets(targets: list[dict], active_rules, ctx: Context, path: str) -> list[Removal] | None:
    removals, ok = [], True
    for index, target in enumerate(targets):
        field, description = f"{path}[{index}]", target["description"]
        if target["rule_id"] is not None:
            match = [r for r in active_rules if r.rule_id == target["rule_id"].strip()]
            if match:
                removals.append(Removal(match[0].rule_id, "rule_id", match[0].summary))
            else:
                ok = False
                ctx.fail("target_not_found", f"There is no active rule {target['rule_id']} ({description}).",
                         field, value=target["rule_id"])
            continue
        mentioned = _mentions(description, ctx.catalog)
        matches = []
        if mentioned:
            for rule in active_rules:
                ids = _scope_ids(rule, ctx.catalog)
                if ids is not None and all(selected <= ids[dim] for dim, selected in mentioned):
                    matches.append(rule)
        if len(matches) == 1:
            removals.append(Removal(matches[0].rule_id, "description", matches[0].summary))
            continue
        ok = False
        if not matches:
            ctx.fail("target_not_found", f"I could not find an active rule that matches '{description}'.", field,
                     value=description)
        else:
            ctx.fail("target_ambiguous", f"Several active rules match '{description}': "
                     + "; ".join(f"{r.rule_id}: {r.summary}" for r in matches) + " Which one do you mean?",
                     field, value=description, candidates=tuple(f"{r.rule_id}: {r.summary}" for r in matches))
    unique = list({r.rule_id: r for r in removals}.values())
    return unique if ok else None


# Entry points.

def _rule_problems(rule: dict, ctx: Context) -> bool:
    if rule["kind"] != "constraint":
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: a change of the data.", "change")
        return True
    return False


def resolve_rule(rule: dict, catalog, *, catalog_fingerprint: str | None = None) -> tuple[ResolvedRule | None, tuple]:
    """Resolve a new draft, or refresh a stored rule with outdated resolution inputs."""
    if rule.get("kind") == "data_change":
        from .data_changes import resolve_data_change
        return resolve_data_change(rule, catalog, catalog_fingerprint or catalog.fingerprint())
    ctx = Context(catalog, rule.get("draft_key"), tuple(rule.get("source_refs", ())))
    if _rule_problems(rule, ctx):
        return None, tuple(ctx.problems)
    family = find_family(rule)
    if family is None:
        bound = rule["bound"]
        ctx.fail("unsupported_rule",
                 f"I cannot apply this kind of rule yet: {rule['measure']} {bound['operator']} "
                 f"{bound['amount']['unit']} ({rule['aggregation']['mode']}, counted by {rule['time']['basis']}).",
                 "measure")
        return None, tuple(ctx.problems)
    if rule["strength"]["mode"] != "hard" and not family.soft:
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: a soft rule with a penalty (supported "
                                     "for totals of spend, quantity and orders).", "strength")
        return None, tuple(ctx.problems)
    ids = resolve_scope(rule["scope"], ctx)
    weeks = resolve_weeks(rule["time"], ctx)
    if ids is None or weeks is None:
        return None, tuple(ctx.problems)
    built = family.build(rule, ids, weeks, ctx)
    if built is None or ctx.problems:
        return None, tuple(ctx.problems)
    checks, defaults, summary = built
    defaults = (*ctx.notes, *defaults)
    scope_ids = {dim: sorted(selected) for dim, selected in ids.items()}
    return ResolvedRule(rule["draft_key"], family.name, summary, scope_ids, weeks, checks, defaults,
                        ctx.source_refs, rule,
                        catalog_fingerprint=catalog_fingerprint if catalog_fingerprint is not None
                        else catalog.fingerprint()), ()


def _inline(selector: dict, scopes: dict, seen=()) -> dict:
    """Replace scope_of_draft references by the referenced rule's selector (unknown keys stay for translate)."""
    if selector["kind"] == "scope_of_draft":
        key = selector["draft_key"]
        target = scopes.get(key, {}).get(selector["dimension"])
        return selector if target is None or key in seen else _inline(target, scopes, (*seen, key))
    if selector["kind"] == "exclude":
        return {**selector, "base": _inline(selector["base"], scopes, seen),
                "excluded": _inline(selector["excluded"], scopes, seen)}
    if selector["kind"] in ("all_of", "any_of"):
        return {**selector, "selectors": [_inline(s, scopes, seen) for s in selector["selectors"]]}
    return selector


def resolve(draft: dict, catalog, active_rules=(), evidence_ids=None) -> Resolution:
    """Resolve a whole model draft against the catalog and the active rules (objects with rule_id,
    draft_rule, summary)."""
    sanity = Context(catalog)
    check_draft(draft, sanity, evidence_ids)
    adds, removes, problems = [], [], list(sanity.problems)
    scopes = {r.draft_rule["draft_key"]: r.draft_rule["scope"] for r in active_rules if "scope" in r.draft_rule}
    scopes.update({rule["draft_key"]: rule["scope"] for operation in draft["operations"]
                   for rule in operation.get("rules", ())})
    for index, operation in enumerate(draft["operations"]):
        if operation["action"] in ("replace", "remove"):
            ctx = Context(catalog, source_refs=tuple(operation["source_refs"]))
            found = resolve_targets(operation["targets"], list(active_rules), ctx, f"operations[{index}].targets")
            problems.extend(ctx.problems)
            removes.extend(found or ())
        for rule in operation.get("rules", ()):
            if "scope" in rule:
                rule = {**rule, "scope": {dim: _inline(s, scopes) for dim, s in rule["scope"].items()}}
            resolved, rule_problems = resolve_rule(rule, catalog)
            problems.extend(rule_problems)
            if resolved is not None:
                adds.append(resolved)
    unique_removes = tuple({r.rule_id: r for r in removes}.values())
    problems = list({(p.code, p.message): p for p in problems}.values())  # rules sharing a group report a gap once
    return Resolution(tuple(adds), unique_removes, tuple(problems), tuple(draft["data_facts"]) if not problems else ())
