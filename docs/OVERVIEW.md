# RuleCast: overview and decision log

Status 2026-12-12, branch `planner`. Everything here was checked against the code and test runs; points that were not run or read directly are marked **INFERRED**. Details live in the other docs:

| Doc | Content |
|---|---|
| `docs/OVERVIEW.md` (this file) | the system in one page, decision log, open items, solve time |
| `docs/RESOLVER.md` | resolver, checks, rule store |
| `docs/MESSAGE.md` | reply step, `handle_message`, conversation state, eval script |
| `docs/PLANNER_ENGINE_GUIDE.md` | the teammate's plan for the planner engine (compiler, solve, verification) |
| `docs/ANALYSIS.md` | analysis of the starter kit: data, planner, interface, example rules, risks |

**In one paragraph.** A planner's message goes through intake, file reader, briefing, the OpenAI model (strict JSON draft), the resolver (exact checks with ids, weeks, units), the checks (data gaps, impossible rules, capacity conflicts) and a template reply; a proposal is stored as pending. The active rules' checks come from the teammate's planner engine (rule selection and resolution refresh), and data changes and stated facts have an effective-data layer. **Not built:** the compiler from checks to CP-SAT, solving with rules, plan verification, explanations, the HTTP server, the root `Dockerfile` and the UI. So no case can score yet.

## 1. The flow

### HTTP service (`rulecast/server.py`, root `Dockerfile`)

```
start  ─► basic plan solved once (no rules, cached in memory) ─► GET /health 200
POST /message ─► intake ─► file reader ─► briefing ─► OpenAI draft ─► resolver ─► candidate (engine: kept active
              rules, effective data) ─► checks ─► solve + check_plan (solver_conflicts hook) ─► reply {type, text}
              ─► proposal: pending change set + candidate plan saved ─► conversation saved
POST /approve ─► RuleStore.approve() ─► candidate plan of that change set published + explanation
GET /plan     ─► published plan, else the basic plan (never changes before /approve)
GET /rules    ─► active rules (id, summary, family, defaults, check types, planner text, draft)
POST /reset   ─► rule store, conversation and plan store emptied; ids restart at R1
```

A proposal is made only with a solved plan that passes `challenge/tests/checker.py` `check_plan()` on the effective data with every kept and new rule. Details in `docs/MESSAGE.md` §6.

## 2. Components

| Component | File : main function | Status | Owner |
|---|---|---|---|
| Intake | `rulecast/agent/intake.py` `prepare_message()` | built | teammate |
| File reader | `rulecast/agent/file_reader.py` `read_attachments()` | built | teammate |
| Briefing | `rulecast/agent/briefing.py` `build_briefing()` | built | teammate |
| Interpreter (OpenAI, strict schema) | `rulecast/agent/interpreter.py` `interpret()`; schema `contracts/openai_rule_draft.schema.json` | built | teammate |
| Resolver | `rulecast/resolver/resolve.py` `resolve()`, `resolve_rule()`; one family per checker check type (`families.py`, `docs/RESOLVER.md` §5); selectors incl. `supplier_country`, `scope_of_draft`, `date_range`, `month` (`translate.py`) | built | me |
| Data changes and stated facts | `rulecast/resolver/data_changes.py`, `rulecast/planning/data.py` `prepare_data()` | built; facts are stored per case and applied before resolving (`docs/MESSAGE.md` §8) | teammate + me |
| Catalog and data issues | `rulecast/resolver/catalog.py` `Catalog.load()`, `from_snapshot()`, `find_issues()`, `fingerprint()` | built | both |
| Checks | `rulecast/resolver/checks.py` `check_resolution()`: data gaps per family, capacity, minimum spend, maximum below minimum | built | me |
| Rule selection and refresh | `rulecast/planning/engine.py` `select_rule_set()`, `prepare_resolved_rules()`, `calculate_candidate()` | built (engine steps 1–3) | teammate |
| Reply step | `rulecast/message.py` `reply_for()` | built | me |
| `handle_message` | `rulecast/message.py` `handle_message()`, `kept_rules()` | built | me |
| Rule store | `rulecast/store/rules.py` `RuleStore` | built | both |
| Conversation store | `rulecast/store/conversation.py` `ConversationStore` | built | teammate |
| Compiler (checks → CP-SAT) | `rulecast/planning/compiler.py` `compile_rules()`: every checker check type (end/start stock min, maximum on arrival, line max, multiple, order size min, sums of spend/quantity/orders hard or soft, lost sales max, cost max) | built | teammate (base), me (other types) |
| Solve with rules | `rulecast/solving.py` `solve_candidate()`: `build_candidate_model()` + kit `planner.solve()` | built | me |
| Plan verification | `rulecast/solving.py` `verify()`: kit `check_plan()` with the rules' checks and `data_changes()` | built | me |
| Solver conflict check | `rulecast/message.py` `solver_conflicts()` → `rulecast/solving.py` `_conflict()`: feasibility runs per active rule | built | me |
| Explanation / plan diff | `rulecast/solving.py` `explain()`: activated/removed rules, order lines and cost before/after | built (template) | me |
| HTTP server and root `Dockerfile` | `rulecast/server.py` `Service`; plan store `rulecast/store/plans.py` (`rulecast_plan`) | built, not yet run | me |
| Eval script | `scripts/eval_cases.py` (calls `handle_message`, Langfuse traces) | built | me |

Tests: `challenge/.venv/Scripts/python -m unittest discover -s tests -p "test_*.py"` → **208 tests, OK** (2026-12-12). No test runs message → proposal → approve → plan, because no plan is computed with rules.

## 3. Solve time under the final test's limits

Measured 2026-12-12: the kit's basic plan (`python planner/planner.py --db data/db.sqlite`, no rules, solver settings unchanged: 8 workers, seed 1, `max_deterministic_time` 60), three runs in a `python:3.12-slim` container with `--cpus=4 --memory=6g` and `ortools==9.15.6755` (Docker 29.1.3, Windows host).

| Run | Wall time (load + build + solve) | Solver time | Status | Cost | Lower bound | Order lines |
|---|---|---|---|---|---|---|
| 1 | 75.4 s | 74.6 s | FEASIBLE | 265,611 € | 264,238 € | 115 |
| 2 | 90.0 s | 89.2 s | FEASIBLE | 265,611 € | 264,238 € | 115 |
| 3 | 83.3 s | 82.4 s | FEASIBLE | 265,611 € | 264,238 € | 115 |

- **It fits into one 300 s call, but not with much room:** 75–90 s for one solve leaves about 210 s. A `/message` that solves a candidate (open decision 1) plus a model call (several seconds) fits; two full solves in one call (for example a candidate plus a separate conflict solve) would be 150–180 s and is the limit of what is comfortable. The 120 min total for all calls also counts every solve (INFERRED from `challenge/INTERFACE.md:24`).
- The three runs gave the same cost and number of lines (the deterministic time limit makes the result repeatable). The cost differs from the earlier unlimited run on 16 CPUs (265,422.28 €, 98–150 s, `docs/ANALYSIS.md`), so the plan depends on the machine (INFERRED: the 8 workers interleave differently on 4 CPUs).
- Rules add constraints, so a solve with rules can take longer or shorter (INFERRED, not measured).

## 4. Decision log

Each line: the decision, and why.

### Interpretation and resolver

| # | Decision | Why |
|---|---|---|
| R1 | The model writes names and meanings only; the resolver computes every id, week and unit. | The model must not compute numbers; the resolver is deterministic and testable without the model. |
| R2 | Rule ids `R1`, `R2`, … per case; `reset()` restarts them. | Matches the test script, which names rules per case. |
| R3 | Names match exactly after trimming, ignoring case; otherwise `name_not_found` with up to 3 close names. | Never guess an entity. |
| R4 | Replace/remove targets: by `rule_id`, else by the catalog names in the target's description; 0 or 2+ matches → question. A rule whose dimension is "all" contains every name of it. | Never guess a target. |
| R5 | Any `unresolved` item from the model blocks the message; one blocked rule blocks the whole message. | All or nothing per message, as the interface treats a message. |
| R6 | `schema_version`, `time.start_policy` and `aggregation.group_by` are not read. | The README defines the start week; the families fix the aggregation. |
| R7 | README defaults applied by the resolver and listed in `applied_defaults`: safety stock from 1 + shortest lead time; order weeks only if week + lead time ≤ 13; lanes without a lead time left out of order limits. | README lines 148, 171, 181. |
| R8 | Days of stock: round up for a minimum, down for a maximum; conditions use the "less than" threshold. | README line 170; whole units. |
| R9 | `sum` checks write `null` for a dimension that covers everything, weeks included. | The checker filters weeks like other dimensions; ex-14 writes `weeks: null`. |
| R10 | `model_unresolved` of kind `missing_information` → `data_gap`; `question: null` → decline. | The cause is a missing value. |
| R11 | `empty_scope` also covers a closure where the supplier delivers none of the selected products; a stock floor with a supplier selector is declined. | No silent no-op rule. |
| R12 | Five resolver modules (`catalog`, `models`, `translate`, `families`, `resolve`), plus `checks`, `data_changes` (teammate), `serialization` (teammate). | Merged from a 9-module plan on request. |

### Checks

| # | Decision | Why |
|---|---|---|
| D1 | Data issues are a field `issues` on `Catalog`; checks in `rulecast/resolver/checks.py`. | One data snapshot; checks need the resolver's `Context` and `Problem`. |
| D4 | Suspicious values are found generically: NULL; non-positive price, lead time, MOQ, capacity, shelf life; a lane price ≥ 10 × the lowest other price of the product (one supplier: ≥ 10 × the category median); a short country code among full names. Factor 10 is one constant, `PRICE_OUTLIER_FACTOR`. | No list of known ids; the kit data separates clearly for any factor between about 3 and 100. |
| D5 | A missing lead time is a data gap for a stock rule only if the product has no lane with a lead time; otherwise it is mentioned in `applied_defaults`. | README: a gap no rule needs must not stop the plan (ex-13 T2 expects a proposal). |
| D6 | A suspicious price is a data gap only for a minimum spend (`>=`) whose scope includes that lane. | A maximum spend avoids the expensive lane by itself (ex-06, ex-16 T4 expect proposals). |
| D7 | `Problem.affected`: names of the products or rules that depend on the problem. | The reply can name both sides. |
| D14 | Capacity check: largest floor per (product, warehouse, week) over new + kept rules vs capacity; new rules alone too high → `impossible_rule` (decline), only together → `rule_conflict` (question) naming the active rules; plus the largest days that fit and a minimum-spend check. | Floors and capacity both limit end-of-week stock, so the sum is a proof. |
| D15 | Active rules' checks come only from the planner engine (`select_rule_set` + `prepare_resolved_rules`, through `kept_rules`); an active rule that no longer resolves is a problem naming its id. | One way to get the active rules' checks (earlier the checks re-resolved on their own and skipped failures silently). `kept_rules` lives in `rulecast/message.py`, because `checks.py` importing `rulecast.planning` would close an import circle (the engine imports `rulecast.resolver`). |
| D16 | The saved `resolved_rule` stays, as a cache with freshness check (fingerprint + `RESOLVER_VERSION`), refreshed by the engine. | The teammate's engine step 2 and data preparation build on it; it re-resolves when the data changes. An earlier "recompute only" decision was reversed for this reason. |

### Reply and `handle_message`

| # | Decision | Why |
|---|---|---|
| D2 | With several problems: decline > data_gap > question; every problem listed, causes first. | No answer fixes an unsupported or impossible rule; a data gap is the more specific cause. |
| D3 | A failed step (briefing, model, rule store, engine) → `question` "please send it again"; `invalid_draft` stays a question. | The test script answers a question with its default answer and retries, so the rule can still become active for later turns; a decline loses it. |
| D9 | Proposal text: summaries + applied defaults + "This replaces/removes Rn: summary" + "Approve to activate."; product names only for keyword selections. | Short, every number from the resolver. |
| D8 | No special handling of a pending proposal when the next reply is not a proposal; only `add_pending` discards an older pending proposal. | Smallest change; no `discard_pending()`. |
| D10 | No special handling of a repeated problem after "Apply the rule exactly as I wrote it." | Treat it like any message. |
| D12 | The existing conversation fields are used as they are; `pending_clarification = {reply_type, problems: [{code, entity, field, value}]}`; attachment chunks carried into `evidence`. | The teammate's briefing already validates and sends them; no change to her files. |
| D17 | Reply texts are templates, no model call. | Every name and number comes from the resolver and checks (no invented values), `mention` words are guaranteed and testable without the model, about 0 s per call, deterministic. Later option: polish only the proposal text, with a check that every name and number survives. |
| D18 | Solver conflict check: only a hook (`solver_conflicts`) after the checks. If built as planned, `UNKNOWN` counts as no conflict and is logged (proposed, not final). | Needs the compiler (`docs/RESOLVER.md` §10.6). |
| D19 | A calendar date range selects every week it touches (Monday–Sunday weeks). | Safe for closures: no order on a closed day. |
| D20 | A stock-value rule asks for the value per unit (`undefined_measure`). | The README defines no stock value; never guess a price. |
| D21 | A start-of-week minimum applies from the first possible arrival, like safety stock. | The plan cannot change the stock earlier. |
| D22 | A `supplier_country` product selection without any/all asks (`quantifier_missing`). | "From Thailand" is ambiguous for products with suppliers in several countries (ex-11 T1). |

### Out of scope so far (decided)

`data_facts` storage, the `supplier_country` selector (ex-11), `== 0` closures and the maximum-stock family (ex-12) were kept out of the checks and reply work.

## 5. Open items

### Decisions to make together (teammate and me)

1. **Closed 2026-12-12: the solve happens during `/message`**, in the `solver_conflicts` hook, only for a proposal; `/approve` publishes the stored candidate. Was: her guide computes and verifies a candidate plan during `/message` and publishes it on `/approve` (`docs/PLANNER_ENGINE_GUIDE.md` §5); `handle_message` does not solve. Her way lets the solve detect conflicts before the proposal (filling `solver_conflicts`), at the cost of one solve inside the 300 s of `/message` (see §3).
2. **Closed 2026-12-12: our own server** `rulecast/server.py` and root `Dockerfile`; reset empties the stores instead of copying a database file (our code never writes the kit tables). Was: our own server (routes as in the skeleton) and a root `Dockerfile`, calling `handle_message` for `/message` and `RuleStore.approve()` + the published candidate for `/approve`, instead of editing `challenge/service_skeleton/server.py`. Reset must clear rules, conversation and any pending candidate (copying `db.original.sqlite` like the skeleton also removes our tables, INFERRED).
3. **Edits to `challenge/planner/planner.py`.** Her guide plans to change `build_model()` and `solve()`; she already added `capacity_by_week`, `price_by_week` and two helpers to `Data`. `Catalog` no longer uses `planner.load_data()`, but `checks.py` copies the planner's largest-order bound. Extend, don't reshape; run all tests after each change.
4. **One data reader per request.** Today `Catalog.capture`, the briefing's own SQL (`briefing.py:61-113`) and `planner.load_data` read the same data separately.
5. **Plan verification.** Use the kit's `checker.check_plan()` instead of writing a second verifier; the resolver's checks are already in its format.
6. **Closed 2026-12-12: stated facts** are kept in the conversation state's `confirmed_facts` for the case, applied before resolving, and a facts-only answer resolves the pending draft again (`docs/MESSAGE.md` §8).
7. **`== 0` closures.** The model wrote "do not order" as `== 0` with `gpt-4.1` (not with `gpt-6.1-terra`); the resolver accepts only `<= 0`. Recommendation: accept `== 0` on order lines as a closure (one line in the `line_cap` family), and keep the prompt's `<= 0` instruction.
8. **Simplify later** (proposal to the teammate, after the main path works): remove `state_token`, the epoch, the write-back in `refresh_resolutions` and the column migration; break the circle store ↔ planning (`RuleStore` reads the conversation table and imports `rulecast.planning.data` inside functions, while the engine imports the store). On my side: drop `_largest_days` if no reply uses it.
9. **Working together.** Agree on the flow before coding; send a short note before changing a shared file (`catalog.py`, `models.py`, `resolve.py`, `rules.py`); run the whole test suite after every pull. Two silent breakages came from parallel edits: her `Catalog.load()` switched off the data-issue scan, and her `data_change` family crashed the checks (both fixed).

**Target structure (proposal, from the integration review).** About 2,900 lines of application code and 208 tests exist, but no plan with a rule yet. The duplicated work came from no agreed flow, parallel edits of the same files, safety machinery before the main path, and layers reading each other's tables. A cleaner shape, without a rewrite:

| Stage | One function | Owner |
|---|---|---|
| load the data once per request | `scenario`: catalog + effective data (facts, data changes) + active rules | one owner |
| understand | `interpret()` → draft | teammate (exists) |
| resolve | `resolve(draft, scenario)` → rules or problems | me (exists) |
| check | `check_resolution(resolution, scenario)` → problems | me (exists) |
| plan | compile + solve + `checker.check_plan()` → orders or infeasible | teammate |
| reply | `reply_for(resolution, plan)` → `{type, text}` | me (exists) |
| HTTP | `/message` = the stages above; `/approve` = `RuleStore.approve()` + publish | one owner |

Next step in this order: agree on items 1–2, then build the compiler for the three families, the solve, the server and a root `Dockerfile`, with one end-to-end test (message → proposal → approve → plan) on ex-01, ex-02 and ex-07.

### Not built

- Compiler, solve with rules, verification, explanation / plan diff, HTTP server, root `Dockerfile`, UI.
- Solver conflict check (`solver_conflicts` hook).
- Soft rules outside the `sum` families (the checker has no penalty there); stock value (needs a value per unit: asks); cost limits for part of the plan; `aggregation.group_by` (e.g. "per month" → one sum per group).
- Using facts stated in the same message for selectors (ex-11 T2: "Mekoralis Trading is in Vietnam" still gives the Mekoralis gap; the Siamelle `'TH'` gap the case accepts is also given).
- Cheap checks `multiple_of` vs `line_max`, minimum order size above the largest line, "cap below MOQ" (`docs/RESOLVER.md` §10.5).
- Langfuse tracing in application code (only `scripts/eval_cases.py` traces).

### Known problems

1. Example drafts in `contracts/examples/openai_rule_drafts.json` use source ids like `attachment:1/record:2`, but the briefing produces `attachment:1/record:2/end-line:2`; a document example copied as-is would fail the resolver's source check (INFERRED; not run with attachments).
2. The briefing reads the rule store's tables with its own SQL (`briefing.py:79-109`), not through `RuleStore`.
3. No temperature is set for the model (no `temperature` in `rulecast/agent/`), so output varies between runs.
4. Bounds have no strict operators (`<`, `>`), so "fewer than 500" becomes `<= 500`.
5. The whole conversation is sent every turn; the prompt does not say that only the current planner message may create operations.
6. Any `unresolved` item blocks the message while an unnecessary question scores 0; the prompt steers towards `unresolved` (`interpreter_instructions.txt`).
7. `contracts/README.md:3` links `../ANALYSIS.md`, which is `docs/ANALYSIS.md` (teammate's file).
8. Not ignored by git: `scripts/eval_results/`, `__MACOSX/`, `--keep-db` folders inside the repo.
9. Local `main` is 8 commits behind `origin/main`.
10. `scripts/eval_cases.py`: the default case list is called `LEVEL_1_2` but contains `ex-12`.
11. `handle_message` does not catch a `ValueError` from `RuleStore.add_pending` (only a bug in our code could cause it), and does not write refreshed resolutions back (`refresh_resolutions`).
12. `handle_message` writes the pending proposal and the conversation through two SQLite connections (`RuleStore`, `ConversationStore`), so not in one transaction. With one caller at a time this is acceptable (INFERRED: the test script sends calls one after another).

### Prompt suggestions for the teammate

Examples with exact catalog names; only `planner_message` may create operations; when not to ask (an unnecessary question scores 0); temperature 0; the `<= 0` closure form.

## 6. Evaluation with the real model (history)

`scripts/eval_cases.py` runs case turns through `handle_message` with `OPENAI_MODEL` and compares the active rules' checks with `after_approval.rules[].checks`; each turn is one Langfuse trace (tag `eval`).

| Run | Model | Cases | Result |
|---|---|---|---|
| earlier scratch script | `gpt-4.1` | ex-01..07 (10 turns) | 4/10 exact; `== 0` closures declined |
| `eval-20261212-105439` (before checks and `handle_message`) | `gpt-6.1-terra` | ex-01..07 + ex-12 | 11/13 exact; ex-12 T2/T3 need the maximum-stock family and a conflict check |

Not re-run since `handle_message`, the checks and the teammate's data layer were added (the fake-model run of `run_turn` on ex-07 gives 3/3 exact). Next real-model run: `scripts/eval_cases.py --cases ex-01 ex-02 ex-03 ex-04 ex-05 ex-06 ex-07 ex-12 ex-13`; expected ex-01..07 exact, ex-13 T1 decline, ex-12 T2 still a decline until the maximum-stock family exists. Read the traces with the Langfuse MCP tools.
