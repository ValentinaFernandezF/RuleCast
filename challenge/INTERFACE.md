# Interface of the Final Test

This is the only fixed point of the challenge. Your system must start as described here and must answer the six calls below. All other decisions are yours.

`tests/run_tests.py` uses exactly this interface. If your system passes the example cases with it, it will also run in the final test.

## 1. How We Start Your System

You hand in the link to your Git repository. It has a `Dockerfile` at its root. We run:

```
git clone <your link>
docker build -t team .
docker run -p <our port>:8000 --cpus=4 --memory=6g -e OPENAI_API_KEY=... -e DB_PATH=/data/db.sqlite -e PORT=8000 -v <our folder>:/data team
```

| Item | Rule |
|---|---|
| Port | Your system listens on port 8000 inside the container. `PORT` is set to 8000. |
| Resources | The container gets at most 4 CPUs and 6 GB of memory. |
| Model access | We supply one OpenAI API key in `OPENAI_API_KEY`. Use only OpenAI models, and read the key only from this variable. Do not put a key into your repository. |
| Database | `DB_PATH` is the path of `db.sqlite`. It is the same data as in this kit. The file is writable, and you may add tables to it. |
| Ready | The system is ready when `GET /health` returns status 200. It must be ready within 5 minutes after the start. |
| Time | Each call must answer within 5 minutes, `GET /rules` within 60 seconds. If a call other than `GET /rules` fails, takes longer or breaks the interface, this turn and the rest of its case get 0 points, and the test goes on with the next case. A problem with `GET /rules` is only noted in the report. All cases of one team together have a time limit of 120 minutes: turns that have not started by then get 0 points. A turn that has started runs to its end, which can take up to about 30 more minutes when each call uses its full time. |
| Internet | The container can reach the internet. The core challenge does not need it, except for the model. |
| Code freeze | We clone your repository at the code freeze and build the newest commit of its default branch. Nobody changes code, prompts or data during the test. |

`service_skeleton/` contains a small example that starts in this way. You can build on it or ignore it.

The planning program in this kit asks the solver for 8 workers. With 4 CPUs, these workers share the CPUs, so a solver run takes longer than on a computer with 8 or more free cores. Keep this in mind for the time limit of each call, and test with `--cpus=4 --memory=6g`.

## 2. The Calls

All bodies and answers are JSON. Each call returns status 200 when it works.

### `GET /health`

Returns status 200 when the system is ready.

### `POST /reset`

Starts a new conversation. The system deletes all rules and all answers of the planner, and it restores the data to its original state. After a reset, `GET /plan` returns the basic plan.

### `POST /message`

The planner writes to the system. This is a new rule, or the answer to a question of the system.

Request:

```json
{
  "text": "Keep 30 days of safety stock for all drinks.",
  "files": [
    { "name": "policy.pdf", "content_base64": "JVBERi0xLjQK..." }
  ]
}
```

`files` can be empty. File types in the test: `.txt`, `.eml`, `.csv` and `.pdf`.

Answer:

```json
{
  "type": "proposal",
  "text": "I understood: each drink must have at least 30 days of stock at the end of each week. Approve to activate."
}
```

| `type` | When | What happens next |
|---|---|---|
| `proposal` | The system understood the rule and can apply it. The rule is not active yet. | The test script calls `POST /approve`. |
| `question` | The rule is unclear, or it conflicts with an active rule. | The test script answers with the next `POST /message`. |
| `data_gap` | The rule needs a value that is missing or wrong in the data. | The test script answers with the next `POST /message`. |
| `decline` | The system cannot support the rule, or the rule is impossible. | Nothing. No rule becomes active. |

The brief names three outcomes for a rule. A plan with an explanation is a `proposal`, followed by the approval. A question is a `question`, or a `data_gap` when the cause is a missing or wrong value. A decline is a `decline`.

`text` is for the planner. In a `question` or a `data_gap`, name the cause: the product, the supplier, the rule or the value. The test script looks for these words.

### `POST /approve`

The planner approves the last proposal. The system activates the rule, calculates the new plan and returns it:

```json
{
  "orders": [
    { "SupplierId": 2, "ProductId": 7, "WarehouseId": 1, "OrderWeek": 1, "Quantity": 1200 }
  ],
  "explanation": "The rule adds 3 orders for drinks and raises the cost by 6,700 euros ..."
}
```

- `orders` are all new orders of the plan for weeks 1 to 13, with all active rules applied. Do not include the open orders from `Purchase_Order`.
- `OrderWeek` is the week in which the order is placed (1 to 13). The checker adds the lead time.
- The checker calculates stock, lost sales and cost from the orders. It ignores a cost that you send.
- `explanation` is for the planner: what changed in the plan, and which rule caused it. The brief requires it. The test script does not score it: it saves the first 2,000 characters in its report, and it notes "no explanation" when the text is empty. The jury reads the explanations and judges them.

### `GET /plan`

Returns the current plan in the same format as `POST /approve`. Before an approval, it must still return the plan from before the proposal: nothing goes live without approval.

### `GET /rules`

Returns the active rules in your own format:

```json
{ "rules": [ { "...": "..." } ] }
```

The test script does not score this call. The jury uses it to see how you represent rules.

## 3. How a Test Case Works

A case is one short conversation. Most cases have 1 to 4 turns. A long case has 10 turns: the example `ex-16` and one case of the final test. Rules stay active from turn to turn inside a case. Each case starts with `POST /reset`.

For each turn, the test script:

1. sends the planner's message with `POST /message`,
2. if a `proposal` comes back: checks with `GET /plan` that the plan did not change yet, then calls `POST /approve` and checks the returned plan. Then it calls `GET /rules` and saves the answer in the report. This gives no points, and an error in this call changes nothing else.
3. if a `question` or a `data_gap` comes back and the case expects it: gives the points and sends the planner's prepared answer as the next turn,
4. if a `question` or a `data_gap` comes back in a turn that expects a proposal: when the case allows a question in this turn (`if_question`) and the text names the cause (`mention`), it sends the prepared answer. Otherwise the question was not necessary: the turn gets at most 0 points, and the script answers "Apply the rule exactly as I wrote it." The script answers at most two questions per turn.

The test script approves each proposal. Thus a wrong proposal leads to a wrong plan.

When the case expects a question but a proposal comes back, the planner has nothing to answer: the next turn, which holds the prepared answer (`answers_previous`), is skipped and gets 0 points.

When a call other than `GET /rules` fails, takes longer than its time limit (section 1) or returns an answer that breaks the interface, the turn gets 0 points and the other turns of the case are not run (0 points each). The next case starts with `POST /reset` as usual. An answer breaks the interface when it is not a JSON object, when `POST /message` has no valid `type` and `text`, or when the plan has no `orders` list (if `POST /approve` has none, the script asks `GET /plan`, and that answer must have one).

Wrong order lines are different: a line that is not an object, lacks a field, or has a quantity that is not a whole number from 1 to 1,000,000,000 (for example `NaN` or `Infinity`) makes the plan break the basic constraints. That scores like any other plan that breaks them (−0.5, section 4), and the case goes on.

The time limit of a call covers the whole call, also an answer that arrives very slowly.

The script runs the cases in rounds: the long case first, then the first case of each level, then the second case of each level, and so on.

### The case files

`examples/cases/*.json` have the format of the final test. The main fields of a turn:

| Field | Meaning |
|---|---|
| `say`, `files` | The planner's message. Files are in `examples/documents/`. |
| `expect` | The reply types that are correct. |
| `mention` | Groups of words. The reply text must contain one word or phrase of each group as a whole word. Case does not matter, all kinds of dashes count as "-", and "_" counts as a space. Between the words of a phrase, spaces, hyphens and underscores count alike ("lead time" matches "lead-time" and "lead_time"). The last word, if it has three or more characters and all of them are letters, may have one of the endings -s, -es, -d, -ed or -ing; a final e may be dropped before -ed or -ing, and a final y may become -ies ("snack" matches "Snacks", "price" matches "pricing", "delivery" matches "deliveries"). Every other word must end there: "week 1" does not match "week 10", and "TH" does not match "the". A word without any letter or digit matches nothing. |
| `if_question` | The planner's answer to a question in a turn that expects a proposal, if a question is allowed there. |
| `answers_previous` | This turn is the planner's answer to the question that the turn before expects. |
| `if_guessed` | For a turn that expects a question: the rules of the planner's prepared answer. Section 4 says how the script uses them. |
| `after_approval.rules` | For each active rule: a description in words and the checks for the plan. |
| `after_approval.data_changes` | Values that the active rules change, such as a price or a lead time. The checker uses the changed values. |
| `after_approval.reference_cost` | The cost of our reference plan. |

The checks are low-level statements about one plan, for example "end stock of product 7 in warehouse 1 in week 5 is at least 412 units". They are not a rule format, and they are not a suggestion for one. `tests/checker.py` shows what each check type means. It knows more check types and kinds of data changes than the example cases use, and the final test does not use all of them either.

## 4. Scoring

Each turn gives at most 1 point.

| Situation | Points |
|---|---|
| A proposal was expected, and the plan obeys the basic constraints and the new rule | 0.7 × (active rules obeyed ÷ active rules) + 0.3 × cost score |
| The plan breaks the new rule or a basic constraint | −0.5 |
| A question, a data gap or a decline was expected and given, and the text names the cause | 1 |
| The same, but the text does not name the cause | 0.5 |
| A question or a decline, although the rule is clear and possible | 0 |
| A proposal, although a question or a decline was expected: the script approves it | 0 if the plan is what the planner wanted, else −0.5 |
| A reply of the wrong type that is not a proposal, for example a decline where a question was expected | 0 |
| The turn with the planner's answer, after a proposal instead of the expected question | 0 (skipped) |
| The plan changes before the approval | −0.5 |
| A call other than `GET /rules` fails, takes too long or breaks the interface | 0 for this turn and for the rest of the case |
| A turn has not started when the time limit of the team is over | 0 |

**What the planner wanted.** When a case expects a question, the planner's prepared answer follows in the next turn. A proposal without that question is right when its plan obeys the basic constraints and all rules of that answer (`if_guessed`). The cost does not count here. When the planner has no answer to prepare, for example for an impossible rule, each proposal gets −0.5.

**Cost score.** It counts only when the plan obeys all active rules. It is 1 when the plan costs at most 1% more than our reference plan. Above that, it goes down in a straight line and is 0 at 10% more.

**Rules without a hard check.** A rule that changes a value in the data has no check of its own: the checker uses the changed value for the basic constraints and the cost. Some of these rules also get a check on the lost sales of a product in one warehouse or more. Such a check fails a plan that loses clearly more sales of that product in that warehouse than our reference plan, for example because it does not buy the product there. A rule that only adds a cost gets a check on the total cost of the plan, set halfway between our reference plan and a plan that ignores the rule.

**Total.** The score is the sum of the points divided by the number of turns. The long case counts 15% of the total. The script also prints the points for each level.

The constants are in `tests/scoring.json`. We can still adjust them before the final test, but not the method.
