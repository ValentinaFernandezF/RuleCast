# RuleCast OpenAI draft contract

Share this guide with [openai_rule_draft.schema.json](openai_rule_draft.schema.json) and [the example drafts](examples/openai_rule_drafts.json). This is the version 1.0 draft contract for the structured interpretation returned by OpenAI. It is derived from [ANALYSIS.md](../ANALYSIS.md) §5 and the [official case interface](../challenge/INTERFACE.md). The phase 3 briefing builder loads this schema unchanged. The phase 4 interpreter parses and validates the model response against it before the caller passes the draft to the Resolver for business checks. Current live smoke-test coverage is recorded in the root README.

## What goes into the model

The briefing supplies the planner's message, source-tagged attachment evidence, a concise current catalog, active policy summaries with their existing IDs, and any pending draft, clarification or confirmed session facts. Read the catalog from SQLite. Source IDs must be assigned by the application before the call. For example, use `planner_message` for current text and a stable identifier linked to the file reader's attachment index and page, record, or line. The IDs in the example file illustrate that registry. They are references to evidence, and must be checked against the actual supplied fragments.

The model extracts named entities and the business meaning. The Resolver verifies their identities and resolves IDs against SQLite. Checks evaluates relevant data dependencies, existing rules and feasibility. A resolved interpretation is a candidate that still needs approval through the application's normal flow.

## Top-level fields

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | `"1.0"` | Contract version. |
| `operations` | Operation array | Add, replace or remove instructions. A message can contain several operations and several rules. |
| `data_facts` | Fact array | Values explicitly supplied or corrected by the planner, with evidence. |
| `unresolved` | Issue array | Ambiguous meaning, unknown references, missing information or concepts outside the supported language. |

Use empty arrays when a category has no entries. A complete answer has at least an operation, fact or issue. When interpretation is blocked, retain the original request in conversation context so it can be resumed. A fact-only response can answer a previous question. No field activates a policy or declares a plan feasible.

## Operations

Each operation is one of these shapes. This avoids irrelevant null fields.

| Action | Required fields |
|---|---|
| `add` | `action`, `rules`, `source_refs` |
| `replace` | `action`, `targets`, `rules`, `source_refs` |
| `remove` | `action`, `targets`, `source_refs` |

A target has `rule_id` (an existing ID or null) and a human-readable `description`. The ID can only come from the supplied active-policy context. The Resolver must verify the ID and description and ask if the intended target remains ambiguous. Add and replace need at least one new rule; replace and remove need at least one verified target. A replacement can create several rules. Explicitly replacing a global rice/curry rule with a Hamburg-only rule removes its former Munich coverage. Adding a stronger future minimum can coexist with earlier minima.

## Rules

### Constraint

| Field | Meaning |
|---|---|
| `draft_key` | Unique local name within the whole response. It is not a permanent database policy ID. |
| `kind` | `"constraint"` |
| `scope` | Product, supplier and warehouse selectors. |
| `time` | Time basis, selected period, and start policy. |
| `measure` | `end_stock`, `start_stock`, `order_line_quantity`, `order_quantity`, `order_count`, `quantity_sum`, `purchase_spend`, `stock_value`, `lost_sales`, or `total_cost`. |
| `aggregation` | `mode` and `group_by`. Modes are `per_line`, `per_order`, `per_product_warehouse_week`, and `sum`. Optional grouping dimensions are represented by an empty or populated array of supplier, product, warehouse, week, or month. |
| `bound` | Operator and amount. Operators are `<=`, `>=`, `==`, and `multiple_of`. Amount has a numeric `value` and `unit` of units, days of stock, weeks of stock, or euros. |
| `conditions` | Array of applicability conditions and exceptions, described below. An empty array means unconditional. |
| `strength` | Either `{mode: "hard"}` or `{mode: "soft", penalty_euros_per_measure_unit: number}`. Soft behavior requires explicit support and interpretation of the planner's preference. |
| `source_refs` | Evidence IDs from the briefing. |

The vocabulary includes extension points described in the audit. It does not imply the compiler currently implements them. For stock value, total cost, soft penalties and other advanced measures, the application and compiler need an agreed precise accounting definition before accepting a candidate. The public examples establish stock floors, arrival ceilings, budgets, caps, multiples and calendar restrictions.

### Data change

Required fields are `draft_key`, `kind: "data_change"`, `scope`, `time`, `change`, and `source_refs`.

The `change` is one of three shapes:

- Set a numeric field with `field`, `operation: "set"`, and `value`.
- Apply a factor with `field`, `operation: "multiply_base_value"`, and `factor`. The base is the original scenario value. Repeated evaluation must not multiply it again.
- Add a supplier/product combination using `field: "supplier_product_lane"`, `operation: "add"`, `price_euros`, `lead_time_weeks`, and `min_order_quantity`. The scope must resolve to one supplier and one product.

Numeric fields are `lane_price`, `lane_lead_time_weeks`, `lane_min_order_quantity`, `warehouse_capacity`, and `warehouse_demand`. Multiplication is defined for all of those except lead time. A permitted JSON shape is subject to compiler support and official time semantics. For example, the supplied checker supports lead-time updates at lane level; weekly lead-time updates need additional semantics before acceptance.

## Selectors

Every scope explicitly has `products`, `suppliers`, and `warehouses`. Each uses one selector shape:

| Kind | Fields and meaning |
|---|---|
| `all` | Select the whole dimension. |
| `match` | `field` and `values`. Fields include name, SKU, category and name-contains. Names within a single list are alternatives. |
| `supplier_country` | `countries` and `quantifier`. Select products by supplier country with `"any"`, `"all"`, or null while ambiguous. |
| `scope_of_draft` | `draft_key` and `dimension`. Refer to another rule's selected set in this same response, for example to express “all others.” |
| `all_of` / `any_of` | `selectors` combines selection expressions using intersection or union. |
| `exclude` | `base` and `excluded` select the base set minus the excluded set. |

The code checks valid combinations. SKU and category belong to product selectors. Supplier-country predicates select products and depend on actual supplier/product links. A draft-scope reference must match its dimension, exist, and avoid reference cycles. A null country quantifier needs an unresolved item and later clarification. An unresolved entity type is captured in `unresolved.entities` and must not be assigned to an arbitrary scope.

## Time and conditions

`time` has `basis`, `selection`, and `start_policy`. Basis is `order_week`, `stock_week`, or `arrival_week`. The period selector is one of:

- `planning_horizon`
- `weeks` with a list of weeks
- `week_range` with inclusive `from_week` and `to_week`
- `from_week` with its first included week
- `date_range` with inclusive ISO dates
- `recurrence` with `every_weeks`, `start_week`, nullable `end_week`, and `match` of `matching_weeks` or `other_weeks`
- `month` with numeric year and month

“This quarter” in the kit maps to the planning horizon. A prohibition on every other week is expressed by applying a zero-quantity constraint to `other_weeks`. Dates are normalized by code using the database calendar.

Start policy is `planning_start`, `first_possible_new_arrival`, or `unspecified` where clarification or defined default semantics are needed. It restricts the selected period further. Safety stock starts at the appropriate first receipt or later policy start; the organizer question about changed lanes remains open.

A condition either compares start/end stock using `kind: "unless"` or `"only_if"`, a measure, time basis, comparison operator and amount, or uses `{kind: "only_if", event: "new_order_arrival"}`. All only-if conditions must hold. Any satisfied unless-condition bypasses the rule. Preserve strict comparisons and the reference week. Any other Boolean condition needs explicit extension.

## Data facts and unresolved items

A fact has `entities`, `field`, `value`, `scope: "current_case"`, and `source_refs`. For example, the planner's “Mekoralis Trading is in Vietnam” identifies the supplier entity and `supplier.country`. Entity references contain `entity_type` and `name`. Lane facts require a supplier and product. Validate the string or number against the actual field. Facts remain application-managed session inputs; the Resolver performs read-only queries.

An unresolved item has `kind`, `field`, `entities`, `description`, nullable `question`, and `source_refs`. Kinds are ambiguous entity, unknown entity, ambiguous scope, ambiguous time, ambiguous rule reference, missing information and unsupported concept. A null question is appropriate when the application must explain a capability limit rather than request a missing fact.

Only include facts grounded in the supplied evidence. The model cannot infer a missing country from a name or silently repair an unusual price. Resolution can discover further data issues after the model returns. Completeness, conflicts, feasibility, and approval remain code-managed states.

## Validation and integration

All properties in a selected object shape are required, additional properties are forbidden, and alternatives use `anyOf`. Nullable fields explicitly permit null. This follows the documented [Structured Outputs schema conventions](https://developers.openai.com/api/docs/guides/structured-outputs).

For the Responses API, use the JSON file as the schema inside:

```python
text={
    "format": {
        "type": "json_schema",
        "name": "rulecast_rule_draft",
        "strict": True,
        "schema": schema,
    }
}
```

The draft contract and examples can be validated locally with a JSON Schema validator. API acceptance and model quality still require a live smoke test. Handle API refusals and incomplete responses before validating the draft.

After structural validation, application code must verify nonempty operation lists where required, unique draft keys, valid source IDs, target rule references, compatible selector dimensions, chronology, horizon bounds, positive multiples, supported field/unit/measure combinations and absence of unresolved blockers. No rule is activated while any issue affecting its meaning or feasibility remains unresolved.

## Official example coverage

| Examples | Fields exercised |
|---|---|
| ex-01, ex-03 | Stock floors in days and units. |
| ex-02 | Supplier closure with placement weeks. |
| ex-04 | Recurrence and stock exception. |
| ex-05 | Warehouse-specific rules and a future threshold added alongside earlier rules. |
| ex-06 | Aggregate purchase budget and excluded category. |
| ex-07 | Replacement followed by removal. |
| ex-08 | Date window and email evidence. |
| ex-09 | Weeks of stock and PDF evidence. |
| ex-10 | Order-line multiple and finalized meeting decision. |
| ex-11 | Country quantifier, complement scope, supplied country fact and clarification context. |
| ex-12 | Existing minimum and proposed maximum checked downstream; clarified category exclusion. |
| ex-13 | Parsed 90-day minimum; capacity impossibility determined downstream. |
| ex-14 | Catalog-derived coconut group and quarterly supplier cap. |
| ex-15 | Weekly warehouse-capacity factor. |
| ex-16 | Cumulative composition, scoped replacement, arrival-conditioned maximum and removal. |
| ex-17 | Three rules from approved rows, with separate evidence references. |

The example drafts illustrate selected instructions from these cases. They are proposed interpreter outputs, rather than actual model responses or an exhaustive scored suite. Solver reference costs and check payloads are reserved for evaluation.
