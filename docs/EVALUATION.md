# Evaluation

How we tested RuleCast, how it scored per level, what a rule costs in time and money, and which failures we know about. Every number comes from the official test report (`report.json`, written by `challenge/tests/run_tests.py`) or from our Langfuse traces. Anything we could not check is marked *INFERRED*.

## Summary

- **Score:** 97.0 % on the 17 example cases in our latest run (run 3), up from 87.6 % in run 1. All 23 turns of the main cases scored full points.
- **No negative points** in runs 2 and 3: no wrong plan was published, and the plan never changed before an approval.
- **Cost per rule:** about **1.3–1.4 US cents** of model use and about **2 minutes**, almost all of it CP-SAT.
- **Time limits:** the slowest call took 147.6 s (limit 300 s); a full run took 59 minutes (limit 120 min).
- **Biggest open problems:** the model sometimes reports a valid rule as "not supported" (prompt), and at the time limit the solver's plan is 1–4 % more expensive than the reference in the long case.

## 1. How we tested

| Test | What it does | Model | Gives points? |
|---|---|---|---|
| **Official test** | `run_tests.py` plays all 17 example cases against our Docker image, started with `--cpus=4 --memory=6g` like the final test | `gpt-6.1-terra` | yes |
| **Langfuse traces** | every call of the official test is traced: each step, its time, the model's tokens and cost. One session per case | `gpt-6.1-terra` | no |
| **Rule check** | `scripts/eval_cases.py` sends each case turn through our pipeline and compares the stored rules with the case's expected checks. No plan is solved, so it is fast | `gpt-6.1-terra` | no |
| **Unit tests** | 234 tests of the resolver, checks, reply step, stores and server, with a fake model and no network | none | no |

We ran the official test three times while building the system. Each run used the current Docker image; section 5 lists what changed between runs.

## 2. Results per level

![Official test score per run](evaluation/score_by_run.png)

The overall score is 0.85 × main cases + 0.15 × long case (ex-16), as in the official scoring.

![Score per level](evaluation/score_by_level.png)

| Level | Cases | Turns | Run 2 | Run 3 |
|---|---|---|---|---|
| 1 | ex-01, ex-02, ex-03 | 3 | 100 % | 100 % |
| 2 | ex-04, ex-05, ex-06, ex-07 | 7 | 100 % | 100 % |
| 3 | ex-08, ex-09, ex-10, ex-17 | 4 | 75 % | 100 % |
| 4 | ex-11, ex-12, ex-13 | 7 | 100 % | 100 % |
| 5 | ex-14, ex-15 | 2 | 100 % | 100 % |
| **Main (1–5)** | 16 cases | 23 | **95.7 %** | **100 %** |
| **Long** | ex-16 | 10 | **96.8 %** | **79.7 %** |
| **Overall** | | | **95.8 %** | **97.0 %** |

How a turn is scored: a proposal gets 0.7 × the share of rules obeyed + 0.3 × a cost score (full up to 1 % above the reference cost, 0 from 10 %). A question, data gap or decline gets 1 with the right cause word, 0.5 without. A wrong plan gets −0.5.

**What the levels show:**
- **Levels 1, 2, 4 and 5 were perfect in both runs.** That includes the turns that must *not* be proposals: the data gap about Mekoralis' missing country (ex-11), the conflict with the active 45-day rule (ex-12) and the impossible 90 days (ex-13).
- **Level 3 went from 75 % to 100 %.** In run 2 the policy PDF of ex-09 was declined (section 4); the prompt change fixed it.
- **The long case went from 96.8 % to 79.7 %.** The same prompt change made turn 8 fail:

![Long case points per turn](evaluation/long_case_by_turn.png)

The case expects the turn-8 limit ("at most 5,000 Pantry units from Lotavana") in every later turn. We declined it, so turns 9 and 10 lose points too. The other points below 1 are cost: every rule obeyed, but the plan is 1–4 % more expensive than the reference (section 4).

## 3. Cost and response time per rule

"Per rule" = the total divided by the rules that became active and were obeyed: 31 rules in both runs.

| | Run 2 | Run 3 |
|---|---|---|
| Model cost per rule | $0.0141 | $0.0127 |
| Model cost, whole run | $0.44 | $0.39 |
| Time per rule (calls of a case ÷ its rules, median over levels) | ~112 s | *not computed* |
| Typical `/message` (median) | 115.5 s | 114.5 s |
| Typical `/approve` | 3.5 s | 3.6 s |
| Slowest call (limit 300 s) | 123.0 s | 147.6 s |
| Whole run (limit 120 min) | 59.5 min | 59.1 min |

![Where the time of a call goes](evaluation/time_per_call.png)

**What the numbers show:**
- **CP-SAT is almost all of the time.** A proposal solves the full plan with every rule: about 107 s of a 115 s call. In run 2, solving was 86 % of all call time. The two OpenAI calls per message (understanding the message, writing the reply) take about 10 s together.
- **A question, data gap or decline takes only about 6–20 s,** because nothing is solved.
- **The model is cheap:** about 0.7 cents per call, with about 7,000 tokens in and 340 out. Prices from Langfuse for `gpt-6.1-terra`: $1.00 per million input tokens, $5.00 per million output tokens.
- **Input grows in long cases:** the whole conversation is sent each turn, from about 7,100 to 15,000 tokens per message in ex-16.
- **Skipping unneeded solves works:** if the plan in force already obeys a new rule, we keep it (ex-16 T2: 0.1 s instead of about 105 s, full points).

At about 2 minutes per proposal turn, roughly 55–60 proposal turns fit into the 120 minutes (*INFERRED*; the number of hidden cases is unknown).

## 4. Known failures

### Seen in the tests

| Failure | Turns | What happened | Cause | Status |
|---|---|---|---|---|
| **A policy document's non-planning clauses block the rule** | ex-09 T1 (runs 1–2) | The model found the right rule (Pantry ≥ 4 weeks of stock), but also reported the PDF's stock-count and write-off clauses as unsupported, which declined the whole message | prompt | fixed in run 3 |
| **A valid rule reported as unsupported** | ex-16 T8 (run 3) | "Lotavana can **deliver** at most 5,000 units": the prompt listed totals only by order week, so the model treated a delivery-week total as unsupported and we declined. The resolver accepts it | prompt | instructions rewritten in a general form (rule forms are examples, not a closed list); not measured yet |
| **Plan 1–4 % above the reference cost** | ex-16 T3–T8, T10 | All rules obeyed, but CP-SAT stops at its 110 s limit with a good plan, not the best one. Cost scores 0.71–0.97 | solver time limit | open |
| **Stated facts were not used** | ex-11 T2 (run 1) | "Mekoralis Trading is in Vietnam" was understood but not stored, so the same data gap came back | code | fixed in run 2 |
| **"Buy the rest elsewhere" asked about** | ex-14 T1 (run 1) | The model asked how to enforce a remark the cheapest plan already follows | prompt | fixed in run 2 |

### Known, but not hit by the example cases

| Failure | Possible effect |
|---|---|
| "Per week" or "per month" in a total is ignored, so "at most 3,000 per week" becomes one total for the quarter | wrong plan (−0.5) |
| "Fewer than 500" is stored as "at most 500" (no strict operators) | off by one unit |
| The model's output varies between runs, because no temperature can be set for this model while it reasons | a case can pass in one run and fail in another |
| A message with only facts and no open question gets "I found no rule", although the facts are stored | 0 if a proposal was expected |
| Closures written as "= 0" instead of "≤ 0" are declined (seen with `gpt-4.1`, not with `gpt-6.1-terra`) | 0 instead of 1 |

## 5. What changed between runs

| From → to | Change | Effect |
|---|---|---|
| Run 1 → 2 | Stated facts are stored for the case and applied before resolving | ex-11 T2: 0 → 1 |
| Run 1 → 2 | Prompt: a remark the cheapest plan already follows is not a rule | ex-14 T1: 0 → 1 |
| Run 1 → 2 | Solver starts from the plan in force; budget 60 → 120 units with a 110 s wall cap | long case 91.5 % → 96.8 %; slowest call 188 s → 123 s |
| Run 1 → 2 | The model writes the reply texts from a fact sheet (template as fallback) | every cause word still found |
| Run 2 → 3 | Prompt rewrite: one form per rule type; `unresolved` only for real blockers | ex-09 T1: 0 → 1, but ex-16 T8: 0.93 → 0 |
| Run 2 → 3 | Skip the solve when the plan in force already obeys all rules | ex-16 T2: about 105 s → 0.1 s |
| Run 2 → 3 | Stop the solver after 30 s without a better plan | rarely triggered; run time 59.5 → 59.1 min |

## Appendix: how the traces were selected

- **Langfuse environment:** `nijat`.
- **Run 2:** 18:42–19:41 UTC on 2026-12-12, 17 sessions `case-…` (one per case), 64 root traces (35 `/message`, 29 `/approve`). Two sessions from a local UI test in the same window were left out.
- **Run 3:** 20:10–21:10 UTC, 17 sessions `case-…`. Left out: one local UI test session and one session named in local time (a local server, not the container). The case of each session is *INFERRED* from the case order and durations.
- **Gaps in run 3:** one ex-05 turn and three "solve" steps (ex-02, ex-06, ex-14) were not traced, so run 3's time and solve totals are lower bounds.
- **Run 1:** 16:45–18:05 UTC, 43 `/message` traces; that image did not trace `/approve`. Its `report.json` was overwritten by run 2, so only the totals above remain.