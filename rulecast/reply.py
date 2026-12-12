"""The reply to the planner: the reply type, the template texts, and the model-written texts (docs/MESSAGE.md §3)."""

import json
import os

from openai import OpenAI, OpenAIError

from rulecast.resolver import Resolution
from rulecast.resolver.models import DATA_GAP, DECLINE, QUESTION
from rulecast.solving import summary

PROPOSAL = "proposal"
PRIORITY = (DECLINE, DATA_GAP, QUESTION)
OPENINGS = {
    QUESTION: "I need an answer before I can apply this:",
    DATA_GAP: "This needs a value that is missing or looks wrong in the data:",
    DECLINE: "I cannot apply this:",
}


# Reply type and template texts (the fallback when no model writes the text).

def reply_type(resolution: Resolution) -> str:
    if resolution.problems:
        kinds = {p.reply_type for p in resolution.problems}
        return next(kind for kind in PRIORITY if kind in kinds)
    return PROPOSAL if resolution.adds or resolution.removes else DECLINE


def _missing(text: str, part: str) -> bool:
    return part.casefold() not in text.casefold()


def problem_line(problem) -> str:
    """The problem's message, plus its entity, value, candidates and affected names when the message lacks them."""
    line = problem.message
    if problem.entity and problem.entity.get("name") and _missing(line, problem.entity["name"]):
        line += f" ({problem.entity['type']}: {problem.entity['name']})"
    if problem.value is not None and not isinstance(problem.value, dict) and _missing(line, str(problem.value)):
        line += f" (value: {problem.value})"
    extra = [c for c in problem.candidates if _missing(line, c)]
    if extra:
        line += " Candidates: " + "; ".join(extra) + "."
    extra = [a for a in problem.affected if _missing(line, a)]
    if extra:
        line += " Affected: " + ", ".join(extra) + "."
    return line


def problem_text(resolution: Resolution) -> str:
    kind = reply_type(resolution)
    ordered = sorted(resolution.problems, key=lambda p: PRIORITY.index(p.reply_type))
    return "\n".join([OPENINGS[kind]] + [f"- {problem_line(p)}" for p in ordered])


def _by_keyword(selector: dict) -> bool:
    if selector["kind"] == "match":
        return selector["field"] == "name_contains"
    parts = selector.get("selectors", []) + [selector[k] for k in ("base", "excluded") if k in selector]
    return any(_by_keyword(part) for part in parts)


def proposal_text(resolution: Resolution, catalog) -> str:
    lines = []
    for rule in resolution.adds:
        lines.append(rule.summary)
        if _by_keyword(rule.draft_rule["scope"]["products"]):
            names = [catalog.products[p]["name"] for p in rule.scope_ids["products"]]
            lines.append("Products matched: " + ", ".join(names) + ".")
        lines += rule.applied_defaults
    verb = "replaces" if resolution.adds else "removes"
    lines += [f"This {verb} {r.rule_id}: {r.summary}" for r in resolution.removes]
    return "I understood:\n" + "\n".join(f"- {line}" for line in lines) + "\nApprove to activate."


def reply_for(resolution: Resolution, catalog, writer=None, *, request: str = "", plan: dict | None = None,
              previous: dict | None = None) -> dict:
    """{type, text}; with a writer the model writes the text from the facts, else (or if it fails) the template."""
    kind = reply_type(resolution)
    if kind == PROPOSAL:
        text = proposal_text(resolution, catalog)
    elif not resolution.problems:
        text = "I cannot apply this: I found no rule in the message."
    else:
        text = problem_text(resolution)
    if writer is not None:
        text = writer.write(kind, reply_facts(resolution, catalog, request, plan, previous), text)
    return {"type": kind, "text": text}


# Facts for the model: everything it may say, nothing it has to work out.

def _line_name(key: tuple, catalog) -> str:
    s, p, w, t = key
    return (f"{catalog.products[p]['name']} from {catalog.suppliers[s]['name']} to {catalog.warehouses[w]['name']}, "
            f"order week {t}")


def plan_change(new: dict, old: dict | None, catalog, most: int = 12) -> dict:
    """The new plan against the plan in force: totals, cost parts, and the order lines that changed most."""
    if old is None:
        return {"plan": summary(new, catalog)}
    quantities = [{(o["SupplierId"], o["ProductId"], o["WarehouseId"], o["OrderWeek"]): o["Quantity"]
                   for o in plan["orders"]} for plan in (old, new)]
    changed = sorted((k for k in quantities[0].keys() | quantities[1].keys()
                      if quantities[0].get(k, 0) != quantities[1].get(k, 0)),
                     key=lambda k: -abs(quantities[1].get(k, 0) - quantities[0].get(k, 0)))
    return {"before": summary(old, catalog), "after": summary(new, catalog),
            "cost_difference_euros": round(new["cost"] - old["cost"], 2), "changed_order_lines": len(changed),
            "largest_changes": [f"{_line_name(k, catalog)}: {quantities[0].get(k, 0)} -> {quantities[1].get(k, 0)} "
                                "units" for k in changed[:most]]}


def reply_facts(resolution: Resolution, catalog, request: str, plan: dict | None, previous: dict | None) -> dict:
    facts = {"planner_message": request}
    if resolution.adds or resolution.removes:
        facts["new_rules"] = [{"rule": r.summary, "defaults_applied": list(r.applied_defaults),
                               "products": [catalog.products[p]["name"] for p in r.scope_ids.get("products", ())]
                               if _by_keyword(r.draft_rule["scope"]["products"]) else "as stated in the rule"}
                              for r in resolution.adds if r.family != "data_change"] + \
                             [{"data_change": r.summary} for r in resolution.adds if r.family == "data_change"]
        facts["replaced_or_removed_rules"] = [f"{r.rule_id}: {r.summary}" for r in resolution.removes]
    if resolution.problems:
        facts["problems"] = [{"what": p.message, "entity": p.entity, "value": p.value, "candidates": list(p.candidates),
                              "affected": list(p.affected)} for p in resolution.problems]
    if plan is not None:
        facts["plan_effect"] = plan_change(plan, previous, catalog)
    return facts


# Model-written texts.

WRITER_SECONDS = 30.0  # one reply text; on timeout or error the template is used
INSTRUCTIONS = """You write the reply of RuleCast, a purchase-planning assistant, to a purchase planner.
You get the reply type and a JSON fact sheet. Write the reply in plain, friendly business English.

Rules:
- Use only the facts given. Never invent a number, name, week or rule. Copy product, supplier and warehouse names,
  units, weeks and euro amounts exactly as they appear in the facts.
- Refer to an existing rule by what it does, in the planner's words (for example "your 45-day minimum for snacks"),
  never by its internal id (R1, R2 ...) alone; you may add the id in brackets after the description, as in the
  planner's rule list.
- Be short: at most about 120 words. Short bullet points are fine; no headings, no tables, no code.
- proposal: say in plain words what the rule will do and for which products, suppliers, warehouses and weeks; mention
  the defaults that were applied; then the effect on the plan (order lines, cost before and after, the most important
  changed orders). If it replaces or removes a rule, say which rule, by what it does. End with: "Approve to activate it."
- question: explain what is unclear or which active rule it conflicts with (described by what it does), naming every
  product, supplier and value of the problems, and ask the question(s) the planner must answer. Do not propose a plan.
- data_gap: name the supplier, product or warehouse and the field whose value is missing or looks wrong, the value
  stored in the data, and the products that depend on it; ask for the correct value.
- decline: say clearly that the rule cannot be applied and why, naming the products, suppliers, warehouses and the
  numbers of the problem (for example the units needed and the capacity), and suggest what would work if the facts
  give it.
- explanation (after approval): what changed in the plan and which rule caused it: rules activated or removed, order
  lines and cost before and after, and the largest changed orders.
"""


class ReplyWriter:
    """Writes reply texts with the OpenAI model (OPENAI_MODEL) from the fact sheets; never raises."""

    def __init__(self, client: OpenAI | None = None, model: str | None = None):
        self.client, self.model = client, model or os.environ.get("OPENAI_MODEL", "")

    def write(self, kind: str, facts: dict, fallback: str) -> str:
        if not self.model:
            return fallback
        try:
            if self.client is None:
                if not os.environ.get("OPENAI_API_KEY", "").strip():
                    return fallback
                self.client = OpenAI(timeout=WRITER_SECONDS, max_retries=1)
            response = self.client.responses.create(
                model=self.model, instructions=INSTRUCTIONS, max_output_tokens=1200, timeout=WRITER_SECONDS,
                input=json.dumps({"reply_type": kind, "facts": facts}, ensure_ascii=False, default=str))
            return (response.output_text or "").strip() or fallback
        except (OpenAIError, ValueError, TypeError, KeyError):
            return fallback



