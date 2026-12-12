"""POST /message: intake -> reader -> briefing -> model -> resolver -> checks -> reply (docs/MESSAGE.md)."""

from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace

from rulecast.agent import build_briefing, prepare_message, read_attachments
from rulecast.agent.briefing import BriefingError
from rulecast.agent.intake import InputIssue
from rulecast.agent.interpreter import interpret
from rulecast.planning import CandidatePreparation, calculate_candidate, prepare_resolved_rules, select_rule_set
from rulecast.resolver import Catalog, Resolution, check_resolution, resolve
from rulecast.resolver.models import DATA_GAP, DECLINE, QUESTION, Problem, rule_intent
from rulecast.store import ConversationStore, RuleStore

PROPOSAL = "proposal"
PRIORITY = (DECLINE, DATA_GAP, QUESTION)
OPENINGS = {
    QUESTION: "I need an answer before I can apply this:",
    DATA_GAP: "This needs a value that is missing or looks wrong in the data:",
    DECLINE: "I cannot apply this:",
}


@dataclass
class MessageResult:
    reply: dict
    draft: dict | None = None
    resolution: Resolution | None = None
    interpretation: object = None
    issue: object = None
    candidate: CandidatePreparation | None = None
    plan: dict | None = None  # the verified candidate plan of a proposal (solve=True)
    change_set: int | None = None  # the pending change set of a proposal


# Reply type and texts.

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


def reply_for(resolution: Resolution, catalog) -> dict:
    kind = reply_type(resolution)
    if kind == PROPOSAL:
        return {"type": PROPOSAL, "text": proposal_text(resolution, catalog)}
    if not resolution.problems:
        return {"type": DECLINE, "text": "I cannot apply this: I found no rule in the message."}
    return {"type": kind, "text": problem_text(resolution)}


def kept_rules(active, resolution: Resolution, catalog) -> tuple[tuple, tuple]:
    """(active rules the change keeps, resolved by the planner engine; problems of those that do not resolve)."""
    change = Resolution(removes=resolution.removes) if resolution.removes else None
    selected = select_rule_set(active, change)
    prepared = prepare_resolved_rules(selected, catalog)
    return prepared.rules, prepared.problems


def solver_conflicts(candidate: CandidatePreparation, database_path, solve: bool) -> tuple[tuple, dict | None]:
    """(problems, plan): solve the candidate with all kept and new rules and verify it (rulecast/plans.py);
    infeasible -> rule_conflict naming the active rules, or impossible_rule; no plan in time or a failed
    check_plan -> decline. Without solve: no problems, no plan."""
    if not solve:
        return (), None
    from rulecast.plans import solve_candidate
    return solve_candidate(candidate, database_path)


def _without_duplicate_additions(resolution: Resolution, active) -> Resolution:
    removed = {r.rule_id for r in resolution.removes}
    intents = [(rule_intent(r.draft_rule), r.rule_id) for r in active if r.rule_id not in removed]
    unique, matching_ids = [], []
    for rule in resolution.adds:
        intent = rule_intent(rule.draft_rule)
        matches = [rule_id for value, rule_id in intents if value == intent]
        if matches:
            matching_ids.extend(rule_id for rule_id in matches if rule_id is not None)
            continue
        intents.append((intent, None))
        unique.append(rule)
    if matching_ids and not unique and not resolution.removes:
        names = ", ".join(sorted(set(matching_ids)))
        return replace(resolution, adds=(), problems=(Problem(
            "already_active", DECLINE, f"This rule is already active ({names}). The plan is unchanged."),))
    return replace(resolution, adds=tuple(unique))


# The whole message.

def _evidence(read) -> list[dict]:
    return [{"text": c.text, "source": asdict(c.source), "source_id": f"attachment:{c.source.attachment_index}/"
             f"{c.source.location}", "name": c.source.name, "location": c.source.location, "role": c.role,
             "fields": c.fields} for c in read.chunks]


def _clarification(kind: str, problems) -> dict:
    return {"reply_type": kind, "problems": [{"code": p.code, "entity": p.entity, "field": p.field,
                                              "value": p.value} for p in problems]}


def _update(context: dict, text: str, reply: dict, waiting: dict | None, read=None, draft=None) -> dict:
    """Add the turn; keep the request pending while a question waits (waiting), else clear it."""
    context["messages"] = context.get("messages", []) + [{"role": "planner", "text": text},
                                                         {"role": "agent", "text": reply["text"]}]
    if waiting is None:
        context.update(pending_request=None, pending_draft=None, pending_clarification=None)
        return context
    context["pending_request"] = context.get("pending_request") or text  # the original request stays
    if draft is not None:
        context["pending_draft"] = draft
    context["pending_clarification"] = waiting
    if read is not None:
        context["evidence"] = context.get("evidence", []) + _evidence(read)
    return context


def handle_message(body, *, database_path, catalog=None, model=None, client=None, step=None,
                   solve: bool = False, interactive: bool = False) -> MessageResult:
    """Run one planner message; never approves or activates anything. solve=True (the server): a proposal
    is only made with a solved, verified candidate plan (MessageResult.plan)."""
    step = step or (lambda name, data: nullcontext(_Quiet()))
    rules, conversation = RuleStore(str(database_path)), ConversationStore(str(database_path))
    prepared = prepare_message(body)
    if isinstance(prepared, InputIssue):
        return MessageResult({"type": DECLINE, "text": f"I could not read the message: {prepared.message} "
                                                       f"(field {prepared.field})."}, issue=prepared)
    snapshot = conversation.load()
    read = read_attachments(prepared)
    with step("briefing", {"text": prepared.text, "files": [f.name for f in prepared.files]}) as span:
        try:
            briefing = build_briefing(read, database_path=database_path)
        except BriefingError as error:
            reply = _ask_again(conversation, snapshot, prepared.text, read, "prepare this message", error,
                               "briefing_error")
            span.update(output=reply, level="ERROR")
            return MessageResult(reply, issue=error)
        span.update(output={"source_ids": sorted(briefing.payload["sources"])})
    model_limits = {"timeout_seconds": 25, "max_retries": 0} if interactive else {}
    interpretation = interpret(briefing, model=model, client=client, **model_limits)
    if not interpretation.ok:
        issue = interpretation.issue
        reply = _ask_again(conversation, snapshot, prepared.text, read, "interpret this message", issue.message,
                           issue.code, issue.field or "")
        return MessageResult(reply, interpretation=interpretation, issue=issue)
    draft = interpretation.draft
    candidate = None
    with step("resolver and checks", draft) as span:
        try:
            # Use the request snapshot rather than a potentially stale caller catalog.
            scenario = rules.resolution_snapshot()
            catalog = Catalog.from_snapshot(scenario["catalog"])
            active = scenario["active_rules"]
            resolution = resolve(draft, catalog, active, set(briefing.payload["sources"]))
            if resolution.ok:
                resolution = _without_duplicate_additions(resolution, active)
            if resolution.ok:
                candidate = calculate_candidate(scenario, active, resolution)
                resolution = replace(resolution, problems=candidate.problems)
                if resolution.ok:
                    catalog = candidate.effective_catalog
                    kept = tuple(r for r in candidate.rules if r.origin == "active")
                    adds = tuple(r.resolved_rule for r in candidate.rules if r.origin == "proposed")
                    resolution = check_resolution(replace(resolution, adds=adds), catalog, kept,
                                                  data=candidate.prepared_data)
        except ValueError as error:
            reply = _ask_again(conversation, snapshot, prepared.text, read, "load the active rules", error,
                               getattr(error, "code", "rule_store_error"))
            span.update(output=reply, level="ERROR")
            return MessageResult(reply, draft, interpretation=interpretation, issue=error)
        plan = None
        if resolution.ok:
            with step("solve", {"solve": solve}) as solve_span:
                problems, plan = solver_conflicts(candidate, database_path, solve)
                solve_span.update(output={"problems": [p.code for p in problems],
                                          "plan": plan and {k: v for k, v in plan.items() if k != "orders"}})
            resolution = replace(resolution, problems=tuple(problems))
        reply = reply_for(resolution, catalog)
        span.update(output={"reply": reply, "problems": [p.code for p in resolution.problems]},
                    level="DEFAULT" if resolution.ok else "WARNING")
    change_set = None
    if reply["type"] == PROPOSAL:
        change_set = rules.add_pending(resolution, prepared.text, [f.name for f in prepared.files])
    waiting = _clarification(reply["type"], resolution.problems) if reply["type"] in (QUESTION, DATA_GAP) else None
    conversation.save(_update(snapshot.context, prepared.text, reply, waiting, read, draft),
                      expected_revision=snapshot.revision)
    return MessageResult(reply, draft, resolution, interpretation,
                         candidate=candidate if resolution.ok else None, plan=plan, change_set=change_set)


def _ask_again(conversation, snapshot, text, read, what: str, error, code: str, field: str = "") -> dict:
    """Save the turn as a waiting question and return it; used when a step fails, never raises."""
    reply = {"type": QUESTION, "text": f"I could not {what} ({error}). Please send it again."}
    waiting = {"reply_type": QUESTION, "problems": [{"code": code, "entity": None, "field": field, "value": None}]}
    conversation.save(_update(snapshot.context, text, reply, waiting, read), expected_revision=snapshot.revision)
    return reply


class _Quiet:
    def update(self, **_):
        pass
