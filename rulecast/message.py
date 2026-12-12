"""The POST /message flow, step by step: intake -> reader -> briefing -> model -> resolver -> checks -> solve ->
reply (rulecast/reply.py) -> save (docs/MESSAGE.md §1)."""

from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace

from rulecast.agent import build_briefing, prepare_message, read_attachments
from rulecast.agent.briefing import BriefingError
from rulecast.agent.intake import InputIssue
from rulecast.agent.interpreter import interpret
from rulecast import solving
from rulecast.planning import CandidatePreparation, calculate_candidate, prepare_resolved_rules, select_rule_set
from rulecast.planning.data import prepare_data
from rulecast.resolver.data_changes import resolve_fact
from rulecast.resolver import Catalog, Resolution, check_resolution, resolve
from rulecast.resolver.models import DATA_GAP, DECLINE, QUESTION, Problem, rule_intent
from rulecast.reply import PROPOSAL, proposal_text, reply_for, reply_type  # noqa: F401 (re-exported)
from rulecast.store import ConversationStore, RuleStore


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


def kept_rules(active, resolution: Resolution, catalog) -> tuple[tuple, tuple]:
    """(active rules the change keeps, resolved by the planner engine; problems of those that do not resolve)."""
    change = Resolution(removes=resolution.removes) if resolution.removes else None
    selected = select_rule_set(active, change)
    prepared = prepare_resolved_rules(selected, catalog)
    return prepared.rules, prepared.problems


def solver_conflicts(candidate: CandidatePreparation, database_path, solve: bool,
                     hint: list | None = None) -> tuple[tuple, dict | None]:
    """(problems, plan): solve the candidate with all kept and new rules and verify it (rulecast/solving.py);
    infeasible -> rule_conflict naming the active rules, or impossible_rule; no plan in time or a failed
    check_plan -> decline. Without solve: no problems, no plan."""
    if not solve:
        return (), None
    return solving.solve_candidate(candidate, database_path, hint=hint)


# Facts the planner states (docs/MESSAGE.md §8).

def _fact_key(fact: dict) -> tuple:
    return fact.get("field"), tuple(sorted((e.get("entity_type"), str(e.get("name", "")).strip().casefold())
                                           for e in fact.get("entities", ())))


def merge_facts(stored: list, new: list, catalog) -> list:
    """The case's facts: the stored ones, plus each valid new fact (a newer value replaces the older one)."""
    merged = {_fact_key(f): f for f in stored}
    for fact in new:
        try:
            resolve_fact(fact, catalog)
        except ValueError:
            continue  # resolve() reports it as invalid_draft
        merged[_fact_key(fact)] = fact
    return list(merged.values())


def with_pending(draft: dict, context: dict, sources):
    """(draft, evidence ids): a message with only facts answers the pending request, so its draft is used."""
    pending = context.get("pending_draft")
    if draft["operations"] or not draft["data_facts"] or not (pending and pending.get("operations")):
        return draft, sources
    return {**pending, "data_facts": []}, None  # its references were checked in its own turn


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


def _update(context: dict, text: str, reply: dict, waiting: dict | None, read=None, draft=None,
            facts: list | None = None) -> dict:
    """Add the turn and the case's facts; keep the request pending while a question waits (waiting), else clear it."""
    context["messages"] = context.get("messages", []) + [{"role": "planner", "text": text},
                                                         {"role": "agent", "text": reply["text"]}]
    if facts is not None:
        context["confirmed_facts"] = facts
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
                   solve: bool = False, current_plan: dict | None = None, writer=None,
                   interactive: bool = False) -> MessageResult:
    """Run one planner message; never approves or activates anything. solve=True (the server): a proposal
    is only made with a solved, verified candidate plan (MessageResult.plan), searched from current_plan (the plan
    in force). writer (rulecast.reply.ReplyWriter): the model writes the reply text; without it, the template."""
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
    candidate, facts = None, None
    with step("resolver and checks", draft) as span:
        try:
            # Use the request snapshot rather than a potentially stale caller catalog.
            scenario = rules.resolution_snapshot()
            catalog = Catalog.from_snapshot(scenario["catalog"])
            facts = merge_facts(scenario["confirmed_facts"], draft["data_facts"], catalog)
            scenario = {**scenario, "confirmed_facts": facts}
            if facts:
                catalog = prepare_data(scenario, (), facts).catalog  # the data as the planner corrected it
            active = scenario["active_rules"]
            draft, sources = with_pending(draft, snapshot.context, set(briefing.payload["sources"]))
            resolution = replace(resolve(draft, catalog, active, sources), confirmed_facts=())
            if resolution.ok:
                resolution = _without_duplicate_additions(resolution, active)
            if resolution.ok and (resolution.adds or resolution.removes):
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
        if resolution.ok and candidate is not None:
            with step("solve", {"solve": solve}) as solve_span:
                problems, plan = solver_conflicts(candidate, database_path, solve,
                                                  current_plan and current_plan["orders"])
                solve_span.update(output={"problems": [p.code for p in problems],
                                          "plan": plan and solving.summary(plan, catalog)})
            resolution = replace(resolution, problems=tuple(problems))
        reply = reply_for(resolution, catalog, writer, request=prepared.text, plan=plan, previous=current_plan)
        span.update(output={"reply": reply, "problems": [p.code for p in resolution.problems]},
                    level="DEFAULT" if resolution.ok else "WARNING")
    change_set = None
    if reply["type"] == PROPOSAL:
        change_set = rules.add_pending(resolution, prepared.text, [f.name for f in prepared.files])
    waiting = _clarification(reply["type"], resolution.problems) if reply["type"] in (QUESTION, DATA_GAP) else None
    conversation.save(_update(snapshot.context, prepared.text, reply, waiting, read, draft, facts),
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
