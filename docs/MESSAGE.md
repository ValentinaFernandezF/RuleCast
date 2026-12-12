# `POST /message`: the reply step and `handle_message`

Code: `rulecast/message.py`. Tests: `tests/test_message.py` (fake model client, no network). The whole system: `docs/OVERVIEW.md`. `handle_message` is the only `/message` flow in `rulecast/`: nothing else there runs intake, briefing, model, resolver and store in sequence (`grep` for the calls; the teammate's `calculate_candidate` only prepares a candidate and is not called by any flow).

## 1. `handle_message`

```python
result = handle_message(body, database_path=DB_PATH, catalog=catalog, model=None, client=None, step=None, solve=False)
result.reply            # {"type": "proposal" | "question" | "data_gap" | "decline", "text": "..."}: what the endpoint returns
result.draft            # the model's draft (or None)
result.resolution       # the Resolution after resolver and checks (or None)
result.interpretation   # the interpreter's result: model, seconds, usage (or None)
result.issue            # InputIssue, BriefingError, ModelIssue or the store/engine ValueError when a step failed
result.plan             # solve=True and a proposal: the verified candidate plan {orders, cost, status, seconds}
result.change_set       # a proposal: the id of the pending change set
```

`model` and `client` go straight to `interpret()` (by default `OPENAI_MODEL` and a client built from `OPENAI_API_KEY`). `step(name, input)` is an optional context-manager factory for tracing spans (the eval script passes its Langfuse spans); by default it does nothing.

`handle_message` **never approves or activates anything**. A proposal only becomes a pending change set, so `GET /plan` cannot change before `POST /approve`. With `solve=True` (the server) a proposal also needs a solved plan that passes `check_plan`; tests and the eval script keep `solve=False` (no 90 s solve per turn).

### Steps, in this order

| # | Step | Code | On failure |
|---|---|---|---|
| 1 | intake | `prepare_message(body)` | `decline` naming the field; the conversation is not changed |
| 2 | file reader | `read_attachments(prepared)` | extraction issues go into the briefing |
| 3 | briefing | `build_briefing(read, database_path=...)` | `BriefingError` → `question` "please send it again" |
| 4 | model | `interpret(briefing, model, client)` | `ModelIssue` (timeout, rate limit, service error, schema mismatch, …) → `question` "please send it again" |
| 5 | active rules and resolver | `RuleStore.list_active()`, `resolve(draft, catalog, active, briefing source ids)`, `kept_rules(active, resolution, catalog)` (the planner engine's `select_rule_set` + `prepare_resolved_rules`, `docs/RESOLVER.md` §3) | problems are normal results; a `ValueError` from the store or a `RuleSelectionError` from the engine → `question` "please send it again", with the error's `code` (or `rule_store_error`) |
| 6 | checks | `check_resolution(resolution + problems of kept rules, catalog, kept)` (`docs/RESOLVER.md` §10) | problems are normal results |
| 7 | solve (hook) | `solver_conflicts(candidate, database_path, solve)`, only when there is no problem so far → `rulecast/solving.py` `solve_candidate()` (§6) | its problems replace the resolution's: `unsupported_rule`, `impossible_rule`, `rule_conflict`, `no_plan`, `plan_check_failed` |
| 8 | reply | `reply_for(resolution, catalog)` (§2, §3) | – |
| 9 | pending proposal | `RuleStore.add_pending(resolution, planner text, file names)` if the reply is a proposal (it discards an older pending proposal itself) | – |
| 10 | conversation | `ConversationStore.save(context, expected_revision=...)`, always last (§4) | `StaleConversationState` is raised: someone else changed the conversation during the call |

Why a failed step becomes a `question` (decision D3 in `docs/OVERVIEW.md`): in a turn that expects a proposal, the test script answers a question with "Apply the rule exactly as I wrote it." and sends it again (up to two times, `challenge/tests/run_tests.py:192-203`). The turn scores at most 0 either way, but the rule can still become active for the rest of the case. A decline would lose it. The three "send it again" replies share one helper, `_ask_again`.

`handle_message` does not write back the resolutions the engine refreshed (`refresh_resolutions`): the next call refreshes them again, at about 0.02 s.

## 2. Reply type

| Situation | Type |
|---|---|
| no problem and something to add or remove | `proposal` |
| no problem and nothing to add or remove | `decline` ("I found no rule in the message") |
| problems | by priority **decline > data_gap > question** over the reply types of all problems (D2). One blocked rule blocks the whole message. |

A message that only states facts answers the pending request: its facts are stored and the pending draft is resolved again (§8). Without a pending request it falls into the second row (decline "I found no rule").

Each problem's reply type comes from `REPLY_TYPES` in `rulecast/resolver/models.py` (or the override `model_unresolved` uses). A decline wins because no answer can make an unsupported or impossible rule work; a data gap wins over a question because it names the more specific cause.

## 3. Reply texts (`rulecast/reply.py`)

**Who writes the text.** In the server, the OpenAI model writes every reply text and the approve explanation (`ReplyWriter`, model `OPENAI_MODEL`, 30 s per text). It gets the reply type and a **fact sheet** (`reply_facts`, `plan_change`): the planner's message, the new rules with their defaults and matched products, replaced or removed rules, the problems with entity, value, candidates and affected names, and the plan's effect: totals and cost parts before and after, the cost difference, and the 12 order lines that changed most, by name. The instructions tell it to use only these facts, copy names, ids and numbers exactly, and say per reply type what the text must contain. If the call fails, times out or returns nothing, the template below is used, so a reply is never lost. Without a writer (the unit tests and the eval script) the templates are used. Decided 2026-12-12; this replaces "templates only".

**Templates (the fallback):**

### How the test script matches `mention` words

`challenge/tests/run_tests.py:105-143` (`contains_words`), described in `challenge/INTERFACE.md:144`:

- `mention` is a list of groups; the text must contain one word or phrase from **every** group. An empty list always passes.
- Text and words are lower-cased, every dash becomes `-`, `_` becomes a space.
- A phrase is split at spaces and hyphens; any run of spaces or hyphens matches between its parts ("lead time" matches "lead-time").
- Whole words only: no letter, digit or `_` directly before or after. Punctuation around a name is fine.
- Only the last part may get an ending (`-s, -es, -d, -ed, -ing`, `y` → `-ies`), and only if it has ≥ 3 letters: "snack" matches "Snacks", but "45" does not match "45th" and "TH" does not match "the".
- The text is cut to 20,000 characters before matching.
- Points: right type and all groups → 1; right type, words missing → 0.5; wrong type → 0. A question in a proposal turn counts as needed only if `if_question` is set **and** the words are found.

What the example cases expect when they do not expect a proposal: ex-11 T1 (question or data_gap; "Mekoralis" or one of the products with suppliers in several countries), ex-11 T2 ("TH" or "Siamelle"), ex-12 T2 (question; "45" or "snack", the active rule's number or category), ex-13 T1 (decline or question; no words). Every other turn of ex-01..ex-17 expects a proposal with no words.

Rules the texts follow so the names always appear: the cause first, in catalog spelling ("Mekoralis Trading", "Coconut Milk 400 ml"); the value as stored (`'TH'`, `195.0`, "missing"); numbers as plain digits with the unit as a separate word ("45 days"); the field in the README's words ("lead time", "capacity"); both sides named (supplier **and** products, new rule **and** active rule id with summary); every problem listed, causes before details.

### Texts

**Question, data gap, decline.** One opening line, then **every** problem on its own line, the problems of the chosen type first:

```
I need an answer before I can apply this:          (question)
This needs a value that is missing or looks wrong in the data:   (data_gap)
I cannot apply this:                               (decline)
- <problem line>
- <problem line>
```

A problem line is the problem's `message` (written by the resolver or the checks, cause first, in catalog spelling), plus whatever of these the message does not already contain: the entity name, the value (scalars only; dict values such as an impossibility's numbers are already in the message), the `candidates`, the `affected` names. So the test script's `mention` words, which are names of products, suppliers, rules or values, always appear (`challenge/INTERFACE.md:79, 144`). `tests/test_message.py` checks this for every problem code with the test script's own `contains_words`.

**Proposal** (D9):

```
I understood:
- <summary of each new rule>
- Products matched: <names>            only when products were selected by keyword (name_contains)
- <each applied default of the rule>   e.g. the week safety stock starts, lanes left out
- This replaces R1: <summary>          ("removes" when nothing new is added)
Approve to activate.
```

Example (ex-01):

```
I understood:
- category Drinks: at least 30 days of stock at the end of each week in all warehouses.
- Safety stock applies from the first week a new order can arrive: week 3 for Ginger Shot 60 ml, Iced Green Tea 500 ml, Oat Drink 1 l, Cold Brew Coffee 250 ml; week 4 for Coconut Water 500 ml, Lime Soda 330 ml.
Approve to activate.
```

## 4. Conversation state

Fields as defined in `rulecast/store/conversation.py:9-17` and validated by `rulecast/agent/briefing.py:150-188`. The briefing sends them to the model as sources `context:message:N`, `context:pending_request`, `context:pending_draft`, `context:pending_clarification` and `context:evidence:N`, so a planner's answer to a question needs no special path: the next message runs the same steps and the model reads the pending request from the context.

| Field | Type (briefing) | Written by `handle_message` |
|---|---|---|
| `messages` | list of `{role: "planner" \| "agent", text}` | every turn except an intake error: the planner's text and the reply text |
| `pending_request` | text or null | question / data_gap / error: the **original** request (an earlier pending request is kept, so a second question still points to the first message); proposal / decline: null |
| `pending_draft` | object or null | question / data_gap: the model's draft of this turn; proposal / decline: null |
| `pending_clarification` | object or null | question / data_gap / error: format below; proposal / decline: null |
| `evidence` | list of objects with `text` | question / data_gap / error: the attachment chunks of this message, because the planner's answer comes without the files. Never cleared during a case (reset clears it). |
| `confirmed_facts` | list | every valid fact the planner stated in this case (§8); cleared only by `/reset` |

**`pending_clarification` format** (for the teammate's briefing and prompt):

```json
{
  "reply_type": "question",
  "problems": [
    {"code": "name_not_found", "entity": {"type": "product", "name": "Olive Oil 500ml"},
     "field": "scope.products", "value": null}
  ]
}
```

- `reply_type`: `question` or `data_gap`.
- `problems`: one entry per problem of the resolution, with the resolver's `code` (`REPLY_TYPES` keys), `entity` (`{type, name}` or null), `field` (draft path or `Table.Column`, may be empty) and `value` (the stored or written value, a number, text, an object such as `{"week", "needed", "capacity", "largest_days"}`, or null).
- For a model or briefing error: one entry with the error code (`service_error`, `api_timeout`, `schema_mismatch`, …, or `briefing_error`), `entity` and `value` null.

**`evidence` item format:**

```json
{"text": "…chunk text…", "source": {"attachment_index": 1, "name": "notes.txt", "location": "line:3"},
 "source_id": "attachment:1/line:3", "name": "notes.txt", "location": "line:3", "role": "document", "fields": null}
```

`source_id` is the id the chunk had in its own turn; in later turns the model cites it as `context:evidence:N`.

## 5. Eval script

`scripts/eval_cases.py` calls `handle_message` for each turn. In a turn that expects a proposal, it answers a question or data gap like the test script: with `if_question` when the type is allowed and the text contains the `mention` words, otherwise with the default answer from `challenge/tests/scoring.json`, at most `MAX_QUESTIONS_PER_TURN` times. A proposal is approved with `RuleStore.approve()` (stand-in for `POST /approve`). Non-proposal turns count as matched when the type is expected and `contains_words(text, mention)` holds; `contains_words` and `MAX_QUESTIONS_PER_TURN` are imported from `challenge/tests/run_tests.py`. Not copied from the test script: skipping the next turn when a proposal came back instead of an expected question.

## 6. Server, solve and plans (`rulecast/server.py`, `rulecast/solving.py`)

`python -m rulecast.server` (root `Dockerfile`) reads `DB_PATH` and `PORT`; one call runs at a time (a lock).

| Endpoint | What it does |
|---|---|
| `GET /health` | 200 once the basic plan is solved (at start, about 75–90 s under `--cpus=4`) |
| `POST /reset` | `RuleStore.reset()`, `ConversationStore.reset()`, `PlanStore.reset()`; ids restart at R1. The kit tables are never written (data changes and facts are applied in memory), so the data is already original. |
| `POST /message` | `handle_message(..., solve=True)`; a proposal's plan is saved as the candidate of its change set (`rulecast_plan`, name `candidate`) |
| `POST /approve` | `RuleStore.approve()`, then the candidate of exactly that change set is published with an explanation; nothing pending → the current plan and "Nothing was waiting for approval" (decision 2026-12-12) |
| `GET /plan` | the published plan, else the basic plan |
| `GET /rules` | active rules: `rule_id`, `summary`, `family`, `applied_defaults`, `check_types`, `planner_text`, `draft_rule` |

An exception in a call is printed; `/message` then answers a `question` "please send it again", other calls a 500.

**Solve (`solve_candidate`).** `build_candidate_model(candidate)` (kit model on the effective data + `compile_rules` for every kept and new rule), then the kit's `planner.solve()` (8 workers, seed 1, deterministic time 60). Then:

| Result | Reply |
|---|---|
| a check type the compiler does not know | `unsupported_rule` → decline |
| plan found, `check_plan` passes (basic constraints and every rule) | proposal; the plan is the candidate |
| plan found, `check_plan` fails | `plan_check_failed` → decline naming the broken rules (decision 2026-12-12) |
| no plan: feasibility-only run (15 s) says INFEASIBLE | new rules alone infeasible → `impossible_rule` (decline); else each active rule is tried with the new rules (15 s each, 90 s in all); those that are infeasible with them, or all if only the combination is → `rule_conflict` (question) naming them |
| no plan, not proven infeasible | `no_plan` → decline with the solver status (decision 2026-12-12) |

**Verification (`verify`).** `checker.check_plan(checker.load_data(db), orders, rules, data_changes)`: the rules' checks in the checker's format (without `data_change` checks) and `data_changes(base, effective)`, the differences between the kit data and the effective data (prices, lead times, MOQ, new lanes, demand, capacity) in `checker.apply_changes` format.

**Explanation (`explain`).** Activated rules with their summaries, removed rules, order lines and cost (checker cost) before and after.

**Time per call (INFERRED, not measured with rules).** Model up to about 60 s (one retry possible), one solve about 75–90 s, a conflict search at most about 105 s more: under 300 s.

### Tracing (only with `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`)

- One Langfuse **session per case**: every `POST /reset` starts a new session id `case-<time>`; all later calls belong to it.
- One trace per call, named by turn: `T1 message`, `T1 approve`, `T2 message`, ...
- `message`: briefing, the OpenAI call, "resolver and checks", and "solve" with a **plan summary** (`plans.summary()`): order lines, cost, the checker's cost parts, lost sales, solver status and seconds, lines per order week, orders/lines/units per supplier. The orders themselves are not traced.
- `approve`: activated and removed rules, the active rule ids, the plan summary before and after, and the explanation.

### Solve settings (`rulecast/solving.py`)

- Every solve with rules **starts from the plan in force** (the published plan, else the basic plan): `_hint()` gives CP-SAT each order line's quantity and whether it is ordered as a hint. After a small rule change most lines stay, so the solver reaches a cheap plan much earlier; the hint is only a start, never a constraint.
- Budget: `SOLVE_WORK = 120` deterministic time (the kit's default is 60) with a wall-clock cap `SOLVE_SECONDS = 110` s. The worst `/message` is the model call, this solve and the conflict search (at most 90 s plus one 15-second run), so it stays under the 300 s limit in normal runs (a model call that times out and is retried can push it over, INFERRED).
- The plan stays reproducible: the same rules and the same plan in force give the same hint, and the cap only binds on a slow machine.

## 7. Not done yet

- A message with only facts and no pending request is declined ("I found no rule"), although its facts are stored. An acknowledgement would need a reply type the interface does not have.
- Closures written as `== 0` instead of `<= 0` are declined.
- `aggregation.group_by` is ignored ("per week" sums become one total).
- A `ValueError` from `RuleStore.add_pending` (its own validation of a resolved rule) is not caught; it would only come from a bug in our code.
- The server has not been run yet (no `run_tests.py` result).

## 8. Stated facts (`confirmed_facts`)

A fact is a value the planner states about the data ("Mekoralis Trading is in Vietnam", "TH means Thailand"). The README says such facts count for the current case. The model writes them into the draft's `data_facts`; the fields it can set are those of `resolve_fact()` (`rulecast/resolver/data_changes.py`): supplier country, lane price, lead time and minimum order quantity, product shelf life, warehouse capacity.

What `handle_message` does with them, in order:

1. **Merge** (`merge_facts`): the facts stored for the case (`confirmed_facts` in the conversation state) plus each fact of this message that `resolve_fact()` accepts. Facts are keyed by field and entities, so a newer value replaces the older one ("actually Laos"). A fact it rejects is not stored; the resolver reports it as `invalid_draft`.
2. **Apply before resolving:** the catalog is rebuilt with the facts applied (`prepare_data()` of the planning engine, the same code the candidate plan uses). `Catalog.issues` is recomputed on the corrected data, so a value the planner corrected is no longer a data gap, and the supplier-country selector sees the corrected country.
3. **A facts-only answer** (`with_pending`): a draft without operations but with facts, while a request is pending, means the planner answered our question. The pending draft is resolved again with the corrected data. Its evidence references were checked in its own turn, so they are not checked again.
4. **Store:** the merged facts are saved in `confirmed_facts` with the turn, whatever the reply type, so every later message, the briefing (it lists them as `context:confirmed_fact:N` sources) and every later plan use them. `/reset` clears them.
5. **Plans:** the facts go to the candidate through the scenario (`scenario["confirmed_facts"]`), not through the proposal, so the active rules and the new rules are resolved and solved on the same corrected data. The `Resolution` itself carries no facts (`confirmed_facts=()`).

