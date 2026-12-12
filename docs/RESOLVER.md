# The resolver

The resolver turns the model's understanding of a planner rule into exact numbers our code can enforce. It covers levels 1 and 2 (example cases ex-01 to ex-07). Code: `rulecast/resolver/` and `rulecast/store/`. Tests: `tests/test_resolver_*.py`.

## 1. What it is for

The planner writes, for example: "Keep 30 days of safety stock for all drinks." The model (the teammate's part) reads this and returns a **draft** in the schema `contracts/openai_rule_draft.schema.json`. The draft says *what* the planner means, in names and meanings:

- products: category "Drinks";
- at least 30 **days of stock**;
- at the end of each week.

The draft has no ids, no unit numbers and no week lists. That is on purpose: the model must not compute numbers. The resolver does that part:

```
planner text ──► model ──► draft (names, meanings) ──► RESOLVER ──► exact checks (ids, weeks, units)
                                                                └──► or problems (→ question / data gap / decline)
```

"30 days of stock for all drinks" becomes, for example, "product 7 in warehouse 1 must have at least **1,521 units** at the end of weeks **4 to 13**", and the same for every other drink and warehouse.

The resolver:

- **never calls the model**, never uses the network;
- **never writes** to the kit's database tables;
- gets **every number** from the database and the README definitions;
- is **deterministic**: the same draft and the same data always give exactly the same output.

## 2. Inputs and outputs

### Input

| Input | What it is |
|---|---|
| `draft` | The model's JSON (one message). |
| `catalog` | The database, loaded once at start-up (`Catalog.load(DB_PATH)`). |
| `active_rules` | The active rules from the rule store, needed to find the targets of "replace" and "remove". |
| `evidence_ids` | Optional: the source ids the model was given (`planner_message`, `attachment:1/page:1`, …), to check `source_refs`. |

### Output: a `Resolution` with three lists

| List | Content |
|---|---|
| `adds` | One `ResolvedRule` per new rule (see below). |
| `removes` | Active rules to remove: `rule_id`, how they were found (`rule_id` or `description`), and their summary. |
| `problems` | Everything that stops the message. **If this list is not empty, nothing may become active.** |

A **ResolvedRule** contains:

| Field | Meaning |
|---|---|
| `draft_key` | Name of the rule in the draft. |
| `family` | Which kind of rule it is: `stock_floor`, `line_cap` or `spend_cap`. |
| `summary` | One sentence for the planner, e.g. "Olive Oil 500 ml: at least 500 units at the end of each week in all warehouses." |
| `scope_ids` | The resolved ids of products, suppliers and warehouses. |
| `weeks` | The weeks the rule selects. |
| `checks` | The exact limits, **in the same format the kit's checker uses** (`challenge/tests/checker.py`), so they can be compared directly with the case files. |
| `applied_defaults` | Every fixed README rule the resolver applied, in words, so the proposal and the explanation can mention it. |
| `source_refs` | Evidence the rule came from. |
| `draft_rule` | The original draft rule. This is what gets stored. |

A **Problem** contains:

| Field | Meaning |
|---|---|
| `code` | What went wrong, e.g. `name_not_found` (full list in §6). |
| `reply_type` | Suggested reply: `question`, `data_gap` or `decline`. |
| `message` | One plain sentence that already names the cause (product, supplier, rule or value). The test script looks for those words. |
| `draft_key`, `field` | Which rule and which part of the draft. |
| `entity`, `value` | The name or value that caused it, as written. |
| `candidates` | Close catalog names ("Did you mean …?") or the candidate rules. |
| `source_refs` | Evidence it refers to. |

## 3. How it works, step by step

For each message, `resolve()` runs these steps. It collects **all** problems instead of stopping at the first, so one reply can name every cause.

1. **Sanity checks on the draft** (`resolve.py`, sanity section):
   - Problems: an empty draft, an "add" without rules, a "remove" without a target, two rules with the same name, unknown evidence ids.
   - Stated data values (`data_facts`) are not supported yet.
   - Anything the model itself marked as unclear (`unresolved`) blocks the message.
2. **Operations:**
   - `add` adds rules next to the active ones.
   - `replace` removes the target rules and adds the new ones, both or nothing.
   - `remove` removes the target rules.
   - Targets are found by `rule_id`, or else by the catalog names in the target's description. Exactly one matching active rule is needed, otherwise it is a question. The resolver never guesses.
3. **Rule family** (`families.py`): the combination of measure, operator, unit and kind of week decides the family. An unknown combination is declined.
4. **Scope to ids** (`translate.py`, scope section):
   - Each selector becomes a set of ids: `all`, a name, a category, a SKU, "all except …".
   - Names are compared exactly, ignoring case and extra spaces. Anything else is `name_not_found`, with up to 3 close names as suggestions.
5. **Time to weeks** (`translate.py`, time section): "weeks 4 to 6", "from week 8", "every second week starting in week 1", or the whole quarter become a list of weeks. A week outside 1-13 is a question.
6. **The README's fixed rules** (`families.py`), applied always and listed in `applied_defaults` (see §4).
7. **Amounts to units** (`translate.py`, units section): days and weeks of stock become whole units with the README formula, using exact fractions (see §4).
8. **Checks:** the family writes the checks in the checker's format.

`resolve_rule(rule, catalog)` does steps 3 to 8 for a single rule. The planning code uses it to rebuild the checks of every active rule from its stored draft rule before each solve. Units are therefore never stored, only recomputed.

## 4. Fixed rules and formulas

| Rule | What the resolver does | Source |
|---|---|---|
| Safety stock applies from the first week a new order can arrive | Per product: weeks from 1 + shortest lead time on. The model's `start_policy` is ignored. | README line 171 |
| Every order must arrive by week 13 | Order-line limits only list order weeks with week + lead time ≤ 13 | README line 148, planner lines 148-149 |
| Lanes without a lead time cannot be ordered | Left out of order-line limits, without a problem, because the rule does not need that value | planner lines 80-85, README line 181 |
| Orders and spend count in the week the order is placed | Order and spend rules use order weeks | README line 168 |
| Conditions on stock use the start-of-week stock after deliveries | The "unless" threshold is compared with the start stock of the order week | README line 173, checker lines 246-248 |

**Days of stock** (README line 170): a stock S has at least N days when S × 91 ≥ N × (sum of the 13 weekly forecasts of that product in that warehouse). Weeks of stock are × 7 days. S is a whole number, so the rounding depends on the meaning:

| Meaning | Whole units |
|---|---|
| at least N days | round **up**: ceil(N × sum / 91) |
| at most N days | round **down**: floor(N × sum / 91) |
| condition "less than N days" | exempt when stock < ceil(N × sum / 91) |
| condition "at most N days" | exempt when stock < floor(N × sum / 91) + 1 |

## 5. Supported rule families (levels 1 and 2)

| Family | Planner says, for example | Check produced | Cases |
|---|---|---|---|
| `stock_floor` | "Keep 30 days of safety stock for all drinks." | `end_stock_min`: `[product, warehouse, week, min units]` | ex-01, ex-03, ex-05 |
| `line_cap` | "Do not order from Wiszelka Partners in weeks 4 to 6." | `line_max`: `[supplier, product, warehouse, order week, max units, exempt below or null]` | ex-02, ex-04, ex-07 |
| `spend_cap` | "In weeks 1 to 4, spend at most 90,000 euros." | `sum`: one total over the selected lines; `null` in a dimension means "all" | ex-06 |

Later levels add rows to the family table in `families.py`. The other parts stay the same.

## 6. Problems

| Code | Reply | When |
|---|---|---|
| `name_not_found` | question | A product, category, supplier or warehouse name is not in the catalog. |
| `empty_scope` | question | The rule selects nothing, or the supplier sells none of the selected products. |
| `week_out_of_range` | question | A week outside 1-13. |
| `no_effect_in_weeks` | question | A stock rule only for weeks before a product's first possible delivery. |
| `target_not_found` / `target_ambiguous` | question | "Replace/remove" matches no active rule, or more than one. |
| `invalid_draft` | question | The draft is inconsistent (empty, duplicate names, bad number, unknown evidence). |
| `model_unresolved` | question, `data_gap` (missing information) or decline (no question possible) | The model marked something as unclear. |
| `unsupported_rule` | decline | A kind of rule not built yet: stated data values, data changes, soft rules, other families. |
| `data_missing` / `data_implausible` | data_gap | (checks, §10) The new rule needs a value that is missing or looks wrong in the data. |
| `impossible_rule` | decline | (checks, §10) The new rule cannot hold in any plan, e.g. more stock than the warehouse holds. |
| `rule_conflict` | question | (checks, §10) The new rule fits alone, but not together with active rules; names those rules. |

## 7. Rule store (`rulecast/store/rules.py`)

- **Where:** two tables in the planning database, `rulecast_rule` and `rulecast_change_set`. The kit's tables are never written.
- **What is stored:** for each rule, the planner's text, the files, the **draft rule**, the summary, its id (`R1`, `R2`, … per case) and its status. No units are stored.
- **Lifecycle:** `pending` → `active` on approval → `replaced` or `removed`. A new message without approval sets the old proposal to `discarded`.
- **Interface:**

| Call | When | Effect |
|---|---|---|
| `add_pending(resolution, planner_text, files)` | after a resolution without problems | stores the proposal; replaces an older one that was not approved |
| `approve()` | `POST /approve` | activates the proposal in one transaction, gives the next ids, marks removed rules |
| `list_active()` | before resolving a message, before solving, `GET /rules` | the active rules in order |
| `reset()` | `POST /reset` | empties the store; ids start at R1 again |

## 8. How to use it

```python
from rulecast.resolver import Catalog, check_resolution, resolve, resolve_rule
from rulecast.store import RuleStore

catalog = Catalog.load(DB_PATH)                 # once, at start-up
store = RuleStore(DB_PATH)

resolution = check_resolution(resolve(draft, catalog, store.list_active()), catalog, store.list_active())
if resolution.ok:
    store.add_pending(resolution, planner_text)      # reply "proposal" with the summaries
else:
    ...                                               # reply from resolution.problems
store.approve()                                       # on POST /approve
checks = [resolve_rule(r.draft_rule, catalog)[0].checks for r in store.list_active()]   # before each solve
```

Run the tests from the repository root:

```bash
challenge/.venv/Scripts/python -m unittest discover -s tests -p "test_*.py"
```

## 9. Example: input and output

The planner writes (ex-03): **"We always want at least 500 units of Olive Oil 500 ml in each warehouse at the end of the week."**

### Input: the model's draft

`tests/fixtures/resolver_drafts/ex-03.json`

```json
{
  "schema_version": "1.0",
  "operations": [{
    "action": "add",
    "rules": [{
      "draft_key": "olive_oil",
      "kind": "constraint",
      "scope": {
        "products":   {"kind": "match", "field": "name", "values": ["Olive Oil 500 ml"]},
        "suppliers":  {"kind": "all"},
        "warehouses": {"kind": "all"}
      },
      "time": {"basis": "stock_week", "selection": {"kind": "planning_horizon"},
               "start_policy": "first_possible_new_arrival"},
      "measure": "end_stock",
      "aggregation": {"mode": "per_product_warehouse_week", "group_by": []},
      "bound": {"operator": ">=", "amount": {"value": 500, "unit": "units"}},
      "conditions": [],
      "strength": {"mode": "hard"},
      "source_refs": ["planner_message"]
    }],
    "source_refs": ["planner_message"]
  }],
  "data_facts": [],
  "unresolved": []
}
```

### What the resolver does with it

1. Sanity: one operation, one rule, nothing unclear. OK.
2. `add`, so it is a new rule.
3. `end_stock`, `>=`, `units`, `stock_week` → family **`stock_floor`**.
4. Scope:
   - "Olive Oil 500 ml" → product **17**;
   - all suppliers → 1-6;
   - all warehouses → **1** (Hamburg), **2** (Munich).
5. Time: the whole quarter → weeks 1-13.
6. Fixed rule: Olive Oil is only sold by Castorella Alimentos (supplier 6), with lead time 3. A new order can arrive from week 1 + 3 = **week 4**, so weeks 1-3 are left out.
7. Amount: 500 units is already in units, no conversion needed.
8. Check: one `end_stock_min` item per warehouse and week: 2 × 10 = 20 items.

### Output: the Resolution

Real output of `resolve()`. The `draft_rule` field (a copy of the input rule) is left out here.

```json
{
  "adds": [{
    "draft_key": "olive_oil",
    "family": "stock_floor",
    "summary": "Olive Oil 500 ml: at least 500 units at the end of each week in all warehouses.",
    "scope_ids": {"products": [17], "suppliers": [1, 2, 3, 4, 5, 6], "warehouses": [1, 2]},
    "weeks": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13],
    "checks": [{
      "type": "end_stock_min",
      "items": [
        [17, 1, 4, 500], [17, 1, 5, 500], [17, 1, 6, 500], [17, 1, 7, 500], [17, 1, 8, 500],
        [17, 1, 9, 500], [17, 1, 10, 500], [17, 1, 11, 500], [17, 1, 12, 500], [17, 1, 13, 500],
        [17, 2, 4, 500], [17, 2, 5, 500], [17, 2, 6, 500], [17, 2, 7, 500], [17, 2, 8, 500],
        [17, 2, 9, 500], [17, 2, 10, 500], [17, 2, 11, 500], [17, 2, 12, 500], [17, 2, 13, 500]
      ]
    }],
    "applied_defaults": [
      "Safety stock applies from the first week a new order can arrive: week 4 for Olive Oil 500 ml."
    ],
    "source_refs": ["planner_message"]
  }],
  "removes": [],
  "problems": []
}
```

Read one item: `[17, 1, 4, 500]` = product 17 (Olive Oil 500 ml), warehouse 1 (Hamburg), end of week 4, at least 500 units. These 20 items are exactly the check of `challenge/examples/cases/ex-03.json`; `tests/test_resolver_cases.py` compares them.

### The same input with a misspelled name

If the model had written `"olive oil 500ml"` (missing space), the resolver does not guess. It returns a problem instead of a rule:

```json
{
  "adds": [],
  "removes": [],
  "problems": [{
    "code": "name_not_found",
    "reply_type": "question",
    "message": "I could not find a product called 'olive oil 500ml'. Did you mean 'Olive Oil 500 ml'?",
    "draft_key": "olive_oil",
    "field": "scope.products",
    "entity": {"type": "product", "name": "olive oil 500ml"},
    "value": null,
    "candidates": ["Olive Oil 500 ml"],
    "source_refs": ["planner_message"]
  }]
}
```

The reply step turns this into a `question` to the planner that names the product.

## 10. Checks (`rulecast/resolver/checks.py`)

`check_resolution(resolution, catalog, active_rules)` runs after `resolve()` and before anything is saved. It re-resolves the active rules (minus the ones the message replaces or removes), checks the **new** rules only, and returns a new `Resolution` with its problems appended. It collects every problem and never stops at the first. Like the resolver, it never calls the model and never writes. The full design is in `docs/CHECKS_AND_REPLY_PLAN.md`, Part A.

### 10.1 Data issues (`Catalog.issues`)

`Catalog.load()` scans `Product`, `Supplier`, `Supplier_Product` and `Warehouse` once with its own read-only query (`find_issues`). The lane that the kit planner skips is included. The rules are generic, never a list of known ids:

| Rule | Kind |
|---|---|
| a NULL in any column | `missing` |
| price, lead time, MOQ, capacity or shelf life ≤ 0 | `implausible` |
| a lane price ≥ `PRICE_OUTLIER_FACTOR` (10) × the lowest other price of the product; for a product with one supplier, ≥ 10 × the median price of its category | `implausible` |
| a country that is a short code (≤ 3 characters) while most values are full names | `implausible` |

On the kit data this finds exactly: Mekoralis country missing, Siamelle country `'TH'`, Wiszelka × Body Lotion lead time missing, Castorella × Surface Cleaner price 195.0, Kitchen Roll shelf life 0. Note: the kit schema already forbids a NULL price, MOQ, capacity or shelf life (`NOT NULL`) and a price, lead time, MOQ or capacity ≤ 0 (`CHECK`). Only a NULL country or lead time and a shelf life ≤ 0 can occur in a valid copy of the kit database. The other rules guard against other data and are tested on a copy without those constraints.

### 10.2 Data gaps: only what the new rule needs

An issue counts only if the rule's checks read that value for the ids the rule resolved (README "Imperfect Data": a gap that no rule needs does not stop the plan).

| Family | Data gap when | No gap |
|---|---|---|
| `stock_floor` | a selected product has **no** lane with a lead time (`data_missing`, names product, suppliers and "lead time"); a selected warehouse has a capacity issue | a product with one lane without a lead time and another with one: the start week comes from the other lane, and `applied_defaults` says so |
| `line_cap` | the rule names exactly one supplier and one product, that lane has no lead time, and the cap is above 0 | a closure (cap 0), or a group of lanes: a lane without a lead time cannot be ordered anyway |
| `spend_cap` | a **minimum** spend (`>=`) whose scope contains a lane with a price issue; any spend rule over a missing price | a maximum spend: the solver avoids an expensive lane by itself |

### 10.3 Impossibility and conflicts without the solver

- **Stock floors vs capacity.** Per warehouse and week, the units needed are the sum over products of the largest floor per (product, warehouse, week). If the new rules alone need more than the capacity → `impossible_rule`. If they fit alone but not with the active floors → `rule_conflict`, naming the active rules that raise a floor in that week (`candidates` = "R1: summary", `affected` = rule ids). Floors are end-of-week stock, and capacity limits end-of-week stock, so this is a proof, not a guess.
- **Largest days that fit.** For one new rule in days or weeks of stock, the problem's `value["largest_days"]` is the largest whole number of days that would still fit, found by a binary search with the same formula. The reply text can offer it.
- **Minimum spend above what can be bought.** A `>=` spend larger than Σ (planner's largest order line × price) over the lanes, warehouses and order weeks in scope → `impossible_rule`. The largest line is the planner's own bound `ceil(22 × average weekly demand) + MOQ`.
- **Later:** the solver conflict check with one on/off literal per rule (plan §A.3), once the compiler exists.
