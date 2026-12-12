# The resolver

The resolver turns the model's understanding of a planner rule into exact numbers our code can enforce. It covers the level 1 and 2 rule families (example cases ex-01 to ex-07), plus data changes and planner-stated facts (added by the teammate, `rulecast/resolver/data_changes.py`). Code: `rulecast/resolver/` and `rulecast/store/rules.py`. Tests: `tests/test_resolver_*.py`. The whole system is described in `docs/OVERVIEW.md`.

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

### Output: a `Resolution`

| Field | Content |
|---|---|
| `adds` | One `ResolvedRule` per new rule (see below). |
| `removes` | Active rules to remove: `rule_id`, how they were found (`rule_id` or `description`), and their summary. |
| `problems` | Everything that stops the message. **If this list is not empty, nothing may become active.** |
| `confirmed_facts` | The draft's `data_facts` (values the planner stated, e.g. a supplier's country), checked against the catalog by `resolve_fact`; only filled when there is no problem. |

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
| `draft_rule` | The original draft rule. The store keeps it as the source of truth. |
| `catalog_fingerprint`, `resolver_version` | What the rule was resolved against (`Catalog.fingerprint()`, `RESOLVER_VERSION` in `models.py`), so a saved copy can be checked for freshness (§7). |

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
| `affected` | Names of the products or rules that depend on the problem (checks, §10), so the reply can name both sides. |

## 3. How it works, step by step

For each message, `resolve()` runs these steps. It collects **all** problems instead of stopping at the first, so one reply can name every cause.

1. **Sanity checks on the draft** (`resolve.py`, sanity section):
   - Problems: an empty draft, an "add" without rules, a "remove" without a target, two rules with the same name, unknown evidence ids.
   - Stated data values (`data_facts`) are checked by `resolve_fact` (`data_changes.py`) and returned as `confirmed_facts`; a fact that names an unknown entity or field is `invalid_draft`.
   - Anything the model itself marked as unclear (`unresolved`) blocks the message.
2. **Operations:**
   - `add` adds rules next to the active ones.
   - `replace` removes the target rules and adds the new ones, both or nothing.
   - `remove` removes the target rules.
   - Targets are found by `rule_id`, or else by the catalog names in the target's description. Exactly one matching active rule is needed, otherwise it is a question. The resolver never guesses.
3. **Rule family** (`families.py`): the combination of measure, operator, unit and kind of week decides the family. An unknown combination is declined. A rule of kind `data_change` goes to `resolve_data_change` (`data_changes.py`) instead.
4. **Scope to ids** (`translate.py`, scope section):
   - Each selector becomes a set of ids: `all`, a name, a category, a SKU, "all except …".
   - Names are compared exactly, ignoring case and extra spaces. Anything else is `name_not_found`, with up to 3 close names as suggestions.
5. **Time to weeks** (`translate.py`, time section): "weeks 4 to 6", "from week 8", "every second week starting in week 1", or the whole quarter become a list of weeks. A week outside 1-13 is a question.
6. **The README's fixed rules** (`families.py`), applied always and listed in `applied_defaults` (see §4).
7. **Amounts to units** (`translate.py`, units section): days and weeks of stock become whole units with the README formula, using exact fractions (see §4).
8. **Checks:** the family writes the checks in the checker's format.

`resolve_rule(rule, catalog)` does steps 3 to 8 for a single rule.

**How the active rules get their checks (one way only).** The rule store saves each resolved rule next to its draft, stamped with the catalog fingerprint and `RESOLVER_VERSION`. Everyone who needs the active rules' checks goes through the planner engine: `select_rule_set(active, change)` (active rules minus the ones the change replaces or removes) and then `prepare_resolved_rules(selected, catalog)`, which reuses a saved resolution while `is_current()` holds and otherwise calls `resolve_rule` on the stored draft (both in `rulecast/planning/engine.py`, teammate). `rulecast/message.py` `kept_rules()` wraps the two for the checks and the eval script. An active rule that no longer resolves becomes a problem naming its rule id; it is never skipped. Re-resolving all rules takes about 0.02 s.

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

## 5. Supported rule families

A family matches on the draft's `measure`, `aggregation.mode`, `bound.operator`, `amount.unit` and `time.basis` (`families.py` `FAMILIES`, `find_family`). Every checker check type (`challenge/tests/checker.py` `check_violations`, `check_plan`) has one family:

| Family | Planner says, for example | Draft (measure, mode, operator, unit, basis) | Check produced | Cases |
|---|---|---|---|---|
| `stock_floor` | "Keep 30 days of safety stock for all drinks." | end_stock, per_product_warehouse_week, >=, units/days/weeks, stock_week | `end_stock_min` `[p, w, week, min]` | ex-01, 03, 05, 12 |
| `start_stock_floor` | "Start every week with at least 200 units." | start_stock, same, >= | `start_stock_min` `[p, w, week, min]` | — |
| `stock_max` | "Never hold more than 30 days of stock." | start_stock or end_stock, same, <=; no condition or `only_if new_order_arrival` | `start_stock_max_on_arrival` `[p, w, week, max]` | ex-12, 16 |
| `line_cap` | "Do not order from Wiszelka in weeks 4 to 6." | order_line_quantity, per_line, <=, units, order_week | `line_max` `[s, p, w, week, max, exempt below]` | ex-02, 04, 07, 08 |
| `line_multiple` | "Order Siamelle only in full pallets of 600." | order_line_quantity, per_line, multiple_of, units, order_week | `multiple` | ex-10 |
| `order_size_floor` | "Each order to X has at least 500 units." | order_quantity, per_order, >=, units, order_week | `order_size_min` | — |
| `spend_cap` | "In weeks 1 to 4, spend at most 90,000 euros." | purchase_spend, sum, <= / >= / ==, euros, order_week; may be soft | `sum` measure spend | ex-06 |
| `quantity_sum` | "Buy at most 3,000 units of coconut products from Lotavana." | quantity_sum / order_quantity / order_line_quantity, sum, <= / >= / ==, units, order_week; may be soft | `sum` measure quantity | ex-14, 16 |
| `order_count` | "At most 4 orders to X." | order_count, sum, <= / >= / ==, units, order_week; may be soft | `sum` measure orders | — |
| `lost_sales_cap` | "Lose at most 100 units of sales." | lost_sales, sum, <=, units, stock_week | `lost_sales_max` | — |
| `cost_cap` | "The plan may cost at most 300,000 euros." | total_cost, sum, <=, euros, any basis; whole plan only | `cost_max` | — |
| `stock_value` | "Keep the stock value under 50,000 euros." | stock_value, any | none: `undefined_measure` question (the README defines no value per unit) | — |
| `data_change` (teammate) | "Munich has only 40 % of its capacity from week 6." | `kind: data_change` | `{"type": "data_change", "change": …}`, applied by `rulecast/planning/data.py` `prepare_data()` | ex-15 |

Rules shared by the families:
- In a check, `null` in a filter (`suppliers`, `products`, `warehouses`, `weeks`) means "all", as `checker.py` `selected_lines` reads it.
- `==` on a sum becomes two `sum` checks (`<=` and `>=`).
- A soft rule is supported only on `sum` families: its `penalty_euros_per_measure_unit` becomes the check's `penalty`. Any other soft rule → `unsupported_rule` (the checker has no penalty elsewhere).
- Time basis `arrival_week` (how the model often writes "never hold more than …" and "can deliver at most …"): accepted for `stock_max` (it applies in arrival weeks anyway) and for the sum families over the **whole horizon** (every order arrives by week 13, so deliveries and orders of the horizon are the same lines; noted in `applied_defaults`). For a sum over some weeks only → `arrival_weeks` question, because the checker counts by order week.
- A maximum stock applies only in weeks with a new arrival, from the product's first possible arrival (1 + shortest lead time); days round **down**. A start-of-week minimum starts from the first possible arrival, like safety stock (decision 2026-12-12).

### Selectors (`translate.py`)

| Selector | How it resolves |
|---|---|
| `all`, `match` (name, sku, category, name_contains), `exclude`, `all_of`, `any_of` | as before (§3) |
| `scope_of_draft` | `resolve()` replaces it by the referenced rule's selector, from the same message or an active rule (`_inline`); an unknown key → `invalid_draft` |
| `supplier_country` | suppliers by `Supplier.Country`; products by the countries of their suppliers (lanes without a lead time count: they still sell the product). `quantifier` any = at least one supplier there, all = every supplier there; `null` → `quantifier_missing` question. A supplier whose country has a `Catalog.issues` entry and **decides** a product's membership → `data_missing` / `data_implausible` naming the supplier and those products. |
| time `date_range` | weeks run Monday to Sunday from `Settings.PlanningStart`; a range selects **every week it touches** (decision 2026-12-12); dates outside the horizon are left out and noted |
| time `month` | a week belongs to the month of its Monday (README) |

Every calendar translation and country rule is written into `applied_defaults` (`Context.notes`).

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
| `unsupported_rule` | decline | A kind of rule not built yet: a soft rule outside the sum families, a condition a family does not support, a cost limit for part of the plan, unsupported data-change fields. |
| `quantifier_missing` | question | A `supplier_country` product selection without any/all. |
| `arrival_weeks` | question | A sum counted by delivery week over only some weeks (orders or deliveries?). |
| `undefined_measure` | question | A measure the README does not define (stock value: which value per unit?). |
| `data_missing` / `data_implausible` | data_gap | (checks, §10) The new rule needs a value that is missing or looks wrong in the data. |
| `impossible_rule` | decline | (checks, §10) The new rule cannot hold in any plan, e.g. more stock than the warehouse holds. |
| `rule_conflict` | question | (checks, §10) The new rule fits alone, but not together with active rules; names those rules. |
| `scope_changed` | question | (planner engine) An active rule's saved scope differs from its scope on the current data; the planner must confirm it. |

## 7. Rule store (`rulecast/store/rules.py`)

- **Where:** two tables in the planning database, `rulecast_rule` and `rulecast_change_set`. The kit's tables are never written.
- **What is stored:** for each rule, the planner's text, the files, the **draft rule**, the summary, its id (`R1`, `R2`, … per case), its status, and the resolved rule (`resolved_rule`, versioned JSON from `rulecast/resolver/serialization.py`) as a cache, see §3. A table `rulecast_store_state` holds an epoch id that `reset()` renews.
- **Lifecycle:** `pending` → `active` on approval → `replaced` or `removed`. A new message without approval sets the old proposal to `discarded`.
- **Interface:**

| Call | When | Effect |
|---|---|---|
| `add_pending(resolution, planner_text, files)` | after a resolution without problems | stores the proposal; replaces an older one that was not approved |
| `approve()` | `POST /approve` | activates the proposal in one transaction, gives the next ids, marks removed rules |
| `list_active()` | before resolving a message, before solving, `GET /rules` | the active rules in order; raises `ValueError` if a saved resolution does not match its draft |
| `resolution_snapshot()` (teammate) | before a candidate calculation | catalog rows, active rules, confirmed facts and a `state_token` in one read |
| `refresh_resolutions(updates, expected_token=…)` (teammate) | after the engine re-resolved stale rules | writes the fresh resolutions back if nothing changed since the snapshot; not called by `handle_message` |
| `reset()` | `POST /reset` | empties the store; ids start at R1 again |

## 8. How to use it

```python
from rulecast.message import kept_rules
from rulecast.resolver import Catalog, Resolution, check_resolution, resolve
from rulecast.store import RuleStore

catalog = Catalog.load(DB_PATH)                 # once, at start-up
store = RuleStore(DB_PATH)

active = store.list_active()
resolution = resolve(draft, catalog, active)
kept, unresolved = kept_rules(active, resolution, catalog)       # through the planner engine
resolution = check_resolution(Resolution(resolution.adds, resolution.removes, resolution.problems + unresolved),
                              catalog, kept)
if resolution.ok:
    store.add_pending(resolution, planner_text)      # reply "proposal" with the summaries
else:
    ...                                               # reply from resolution.problems
store.approve()                                       # on POST /approve
checks = [r.resolved_rule.checks for r in kept_rules(store.list_active(), Resolution(), catalog)[0]]  # before a solve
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

`check_resolution(resolution, catalog, kept_rules)` runs after `resolve()` and before anything is saved. `kept_rules` are the active rules the change keeps, already resolved by the planner engine (§3); the function does not select or resolve active rules itself. It checks the **new** rules only (active rules passed when they were added) and returns the same `Resolution` with its problems appended, keeping `confirmed_facts`. It collects every problem and never stops at the first. Like the resolver, it never calls the model and never writes. Families without a data-gap rule (`data_change`) are skipped by the data-gap step.

### 10.1 Data issues (`Catalog.issues`)

`Catalog.from_snapshot()` (used by `Catalog.load()` and by the planner engine for corrected data) scans the captured `Product`, `Supplier`, `Supplier_Product` and `Warehouse` rows (`find_issues`). The lane without a lead time is included, because the rows come straight from the tables. The rules are generic, never a list of known ids:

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
| `start_stock_floor`, `stock_max` | as `stock_floor` (lead times give the start week; capacity) | as `stock_floor` |
| `line_multiple`, `order_size_floor` | a lane in scope has a missing or non-positive MOQ | — |
| `cost_cap` | any lane has a **missing** price (the total cost reads every price) | an implausible price: a maximum, like a spend maximum |
| `supplier_country` selector | in the resolver (see §5 Selectors) | a supplier with a bad country whose products are decided by other suppliers |
| `quantity_sum`, `order_count`, `lost_sales_cap` | — (they read no value with known issues) | |

### 10.3 Impossibility and conflicts without the solver

- **Stock floors vs capacity.** Per warehouse and week, the units needed are the sum over products of the largest floor per (product, warehouse, week). If the new rules alone need more than the capacity → `impossible_rule`. If they fit alone but not with the active floors → `rule_conflict`, naming the active rules that raise a floor in that week (`candidates` = "R1: summary", `affected` = rule ids). Floors are end-of-week stock, and capacity limits end-of-week stock, so this is a proof, not a guess.
- **Largest days that fit.** For one new rule in days or weeks of stock, the problem's `value["largest_days"]` is the largest whole number of days that would still fit, found by a binary search with the same formula. The reply text can offer it.
- **Minimum spend above what can be bought.** A `>=` spend larger than Σ (planner's largest order line × price) over the lanes, warehouses and order weeks in scope → `impossible_rule`. The largest line is the planner's own bound `ceil(22 × average weekly demand) + MOQ`.
- **Maximum below minimum.** For the same (product, warehouse, week), a `start_stock_max_on_arrival` below an `end_stock_min` or `start_stock_min`: in an arrival week, start stock ≥ end stock ≥ minimum > maximum (README line 172, `checker.py:234-241`). Both from the new rules → `impossible_rule`; one side active → `rule_conflict` naming that rule, with one example (product, warehouse, week, both values) and every affected product (ex-12 T2). Two active rules are not compared again. INFERRED: a strong signal, not a full proof, because a product could get no arrival at all.
- **Not built:** a `line_max` with 0 < max < MOQ of a lane is a closure in disguise (that lane can only get 0); the plan was to mention it in `applied_defaults`, not to raise a problem.

Verified on the kit data for ex-13 (all products; capacity Hamburg 86,000, Munich 81,000; largest week): 25 days need 40,958 / 38,425 units (fits, ex-13 T2 proposal); 52 days 85,178 / 79,902 (fits); 53 days 86,822 / 81,441 (does not fit); 90 days 147,416 / 138,285 (ex-13 T1 decline). Tests compute these sums from the catalog instead of copying them.

### 10.4 Order of the checks

| Order | Step | Runs on | Problem codes → reply type |
|---|---|---|---|
| 0 | resolver | the draft | existing codes; its problems do not stop steps 1–3, so one reply names every cause |
| 1 | kept active rules (`kept_rules`) | active rules minus removals | the resolver's codes for an active rule that no longer resolves, named "Active rule Rn"; `scope_changed` |
| 2 | data gaps | new rules | `data_missing`, `data_implausible` → data_gap |
| 3 | impossibility, new rules alone | new rules | `impossible_rule` → decline |
| 4 | capacity conflicts with active floors; maximum below minimum | new + kept rules | `rule_conflict` → question (`impossible_rule` when only new rules clash) |
| 5 | solver conflict check (**not built**) | new + kept rules | `impossible_rule`, `rule_conflict`; only when 0–4 found nothing |

### 10.5 Design notes for the families (built 2026-12-12 except where marked)

Data gaps, same mechanism (fields the family reads ∩ `Catalog.issues`, limited to the resolved ids):

| Next family / selector | Data gap when |
|---|---|
| `supplier_country` selector (ex-11) | a supplier of a candidate product has a missing country (ex-11 T1: Mekoralis) or an inconsistent spelling (ex-11 T2: Siamelle `'TH'`); name the supplier **and** the products whose selection depends on it |
| maximum stock (`start_stock_max_on_arrival`, ex-12, ex-16 T7) | as `stock_floor` |
| shelf-life rules (**not built**, no checker type) | a selected product has a missing or non-positive shelf life (Kitchen Roll 4-pack, 0) |
| multiple / minimum quantity (ex-10, ex-16 T3) | a lane in scope has a missing or non-positive MOQ |
| a rule that names one lane | that lane's lead time, price or MOQ is missing or implausible |
| data changes (ex-15) | the base value of a `multiply_base_value` change is missing or implausible |

Once data changes and facts apply, the checks must read the effective values (base data + approved changes and facts), because a change can repair a gap (INFERRED).

Cheap impossibility checks for the next families:

| Family | Cheap check |
|---|---|
| maximum stock on arrival | pairwise with floors: for the same (product, warehouse, week), a maximum below an active minimum. In an arrival week, start stock ≥ end stock ≥ minimum > maximum (README line 172, `checker.py:234-241`). This is ex-12 T2 (max 30 days vs the active 45 days for snacks) → `rule_conflict`. INFERRED: a strong signal, not a full proof, because a product could get no arrival at all. |
| quantity sum / multiple / minimum order size (**not built**) | `multiple_of m` with an active `line_max` 0 < max < m on the same line; a minimum order size above the planner's largest line |
| capacity data change (ex-15) | the reduced capacity against the active floors, with the same sum as §10.3 |
| lost-sales / cost caps | none without the solver |

### 10.6 Solver conflict check (design, not built)

`rulecast/message.py` `solver_conflicts()` is the hook; it returns no problems until the compiler exists.

1. Build the base model (kit `build_model`) on the effective data. Compile every kept and new rule behind one Boolean literal `on[r]` (`OnlyEnforceIf(on[r])`).
2. Add all `on[r]` as assumptions; solve for feasibility only (no objective) with a short fixed budget (deterministic time, fixed seed and workers, like `planner.py` `solve()`).
3. `INFEASIBLE`: `sufficient_assumptions_for_infeasibility()` gives literals that cannot all hold. Only new rules → `impossible_rule` (decline); with active rules → `rule_conflict` (question) naming them by id and summary.
4. `FEASIBLE` / `OPTIMAL`: no conflict. `UNKNOWN` (budget used up): not proven; propose and log it. A timeout is never reported as proof.

It needs from the compiler: "add one resolved rule's checks to a model behind a given literal", a feasibility-only solve with a budget, and the literal → rule id map. The teammate's engine may instead solve the full candidate during `/message`; then infeasibility of that solve fills this hook (open decision, `docs/OVERVIEW.md`).
