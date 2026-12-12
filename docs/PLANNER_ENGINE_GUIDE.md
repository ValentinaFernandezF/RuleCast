# Planner Engine and CP-SAT: How It Works and What We Need to Build

**Today, the planning calculation uses the database and the basic conditions written in Python. User rules are not connected to that calculation yet. Our job is to make the Planner engine include them before calling CP-SAT.**

## 1. What are the Planner engine and CP-SAT?

The **Planner engine** is our Python program. It prepares the problem that needs to be solved.

**CP-SAT** is the mathematical solver from Google's OR-Tools library. It receives that problem and searches for purchase quantities that satisfy its conditions at the lowest cost it can find.

A **plan** is the resulting list of purchases: what product to buy, from which supplier, for which warehouse, in which week, and how much.

| Part | Its job |
|---|---|
| Planner engine | Prepare the data, decisions, conditions, and cost formula. |
| CP-SAT | Choose values for those decisions. |

## 2. How the current code works

The current calculation follows three steps:

```python
data = planner.load_data(str(DB_PATH))
model = planner.build_model(data)
result = planner.solve(model)
```

**Step 1: Read the database.** Our Python code reads stock, demand, prices, suppliers, delivery times, minimum purchase quantities, and warehouse capacities. CP-SAT does not read the database itself.

**Step 2: Build the mathematical model.** A model is an object in memory containing:

- **Decisions:** how much to buy for each supplier, product, warehouse, and week.
- **Conditions:** purchases must respect minimum quantities and delivery times; stock must follow arrivals and sales; end-of-week stock must fit in the warehouse.
- **A cost formula:** purchases, fixed order costs, storage, and penalties for unserved demand, minus the value of remaining stock.

**Step 3: Run CP-SAT.** The solver chooses purchase quantities for the whole problem together. Our code reads those quantities and turns them into the purchase list.

CP-SAT uses deductions and search to rule out impossible combinations and improve valid solutions. The starter configures **eight worker threads** to help search the same problem. We do not assign a worker to each database table or product.

The solver can return a valid plan without having proved that it is the cheapest possible one.

## 3. What is missing today?

The starter server contains this comment between building the model and running the solver:

```python
# TODO: apply each active rule to the model.
```

**That step has not been implemented.** The calculation receives a `rules` argument, but does not use it to add conditions.

Our OpenAI interpreter, resolver, and Rule Store exist as separate components. The starter server still declines incoming rules and does not connect those components to the planning calculation.

For example, the user says:

> Do not order from Wiszelka in weeks 4, 5, and 6.

Today, that instruction does not add a prohibition to the mathematical model. The solver can therefore still choose those purchases.

Saving a rule in the Rule Store does not automatically make CP-SAT enforce it.

## 4. How we should implement the new Planner engine

We should keep the existing purchasing model as a starting point and add the following steps. **This is the proposed flow, not a connection that already works.** Use the same database information throughout one calculation.

**The new filenames and function names below are proposed implementation names. They do not exist yet.** We will create a `rulecast/planning/` package, including `__init__.py`, for the new planning code. We will also edit the existing planner and service functions where indicated.

We will follow the same instruction through the steps:

> Do not order from Wiszelka in weeks 4, 5, and 6.

### Step 1: Collect the rules for this calculation

Read the saved rules marked **active** using the Rule Store. For a proposed change, also include its new rules and exclude the old rules it explicitly replaces or removes. Prepare this list in memory without activating anything yet.

**Example:** If a stock-minimum rule is already active, the candidate calculation must include that rule **and** the new Wiszelka closure.

**Technical work:**

- Create `rulecast/planning/engine.py` with `calculate_candidate(snapshot, active_rules, proposed_change=None)`. The snapshot contains the business data, confirmed session facts, and a state revision for this calculation; `proposed_change` contains the resolver's proposed additions and removals.
- Add `select_rule_set(active_rules, proposed_change)` in that file. Keep active stored drafts except explicitly removed IDs, then include proposed additions. Return a consistent rule list that also retains IDs for diagnostics.
- In the service, use the existing `RuleStore.list_active()` and capture its result together with the business data before calling the Engine. Coordinate these reads so a reset or approval cannot mix two different states.
- Do not call `RuleStore.approve()` here. This function calculates a candidate without activating it.

**Output:** The complete list of rules this candidate must respect.

**Why:** Applying the latest message alone could make the plan forget earlier requirements.

### Step 2: Resolve the rules into precise information

Pass the stored structured rules through our resolver. It looks up database IDs and converts the supported dates and units into the weeks and quantities used by the calculation. This is our code, so it does not require another OpenAI call.

**Example:** The closure becomes: supplier ID **5**, order weeks **4, 5, and 6**, maximum purchase quantity **0**. "Wiszelka" is now tied to one exact supplier.

**Technical work:**

- Add `resolve_selected_rules(selected_rules, catalog)` to `engine.py`. For stored drafts, reuse the existing `resolve_rule(draft_rule, catalog)` from `rulecast/resolver/resolve.py`. For a proposed rule already resolved against the same snapshot, its result can be reused.
- Extend `rulecast/resolver/catalog.py` with `Catalog.from_snapshot(snapshot)`. It should build the lookup information from our captured data instead of independently reopening the database for this calculation.
- Return the resolved rules or their problems. Stop before solving if any required rule cannot be resolved. Keep the existing OpenAI JSON schema.

**Output:** Rules with concrete references and numbers. If something is ambiguous, unsupported, or missing, return the problem instead of guessing.

**Why:** The mathematical model needs exact selections, not names that it must interpret.

### Step 3: Prepare the business values the calculation must use

Start from the database values: stock, demand, prices, delivery times, minimum quantities, and capacity. Incorporate supported, confirmed corrections and any data changes required by the selected rules.

**Example:** The Wiszelka closure does not change a price or delivery time, so it leaves those values as they are. It will become a purchase restriction in step 5. A rule changing warehouse capacity would instead change the capacity values prepared here.

**Technical work:**

- Create `rulecast/planning/data.py`. Add `load_snapshot(database_path)` to capture the base business data, including fields needed by the resolver and relevant missing values.
- Add `prepare_data(snapshot, resolved_rules, confirmed_facts)` to return a separate data copy with the supported changes applied. Extend the resolver when adding data-change or fact support; it currently rejects those meanings.
- Extend the existing `Data` representation in `challenge/planner/planner.py` to hold weekly values where needed. For example, `capacity_by_week[(warehouse_id, week)]` can hold each applicable capacity. Add a helper to retrieve that week's capacity.
- Calculate percentage changes from their defined base values. Do not overwrite the original database just to evaluate a proposal.

The service loads the snapshot before step 1. This step prepares the values from that same snapshot. If a correction or data change affects a resolved value, such as a stock minimum calculated from demand, resolve the affected requirement again using the effective data before building the model. Preserve the documented start-week semantics rather than changing them automatically.

**Output:** The business values for this candidate calculation, without changing the published plan.

**Why:** A correct restriction applied to outdated prices or capacities can still produce the wrong plan.

### Step 4: Build the basic mathematical model

Use those prepared values to create the purchase variables, stock relationships, minimum-order conditions, capacity limits, and cost formula. Reuse and extend the starter's `build_model()` for this work.

At this point, a purchase variable is an unanswered question such as: "How much should we buy from Wiszelka, for this product and warehouse, in week 4?" The solver has not chosen its quantity yet.

**Output:** A model containing the basic purchasing problem. The personalized purchase restrictions still need to be added.

**Technical work:** Edit the existing `build_model(data)` in `challenge/planner/planner.py`. Keep its purchasing and stock relationships, but read the prepared weekly capacities and prices instead of assuming one fixed value. Adjust variable bounds to allow the supported scenarios. Call it from `engine.py` to obtain a new model object for each calculation; do not run the solver yet.

**Why:** A fresh model gives us a clean calculation and prevents a removed rule from remaining inside an older model.

### Step 5: Use the Compiler to add the user rules

The **Compiler** is our translation code. It takes each resolved rule and adds the corresponding mathematical conditions to the model from step 4.

**Example:** It finds every purchase variable for supplier **5** in order weeks **4, 5, and 6**, across the affected products and warehouses. For each one, it adds:

```text
This purchase quantity must equal zero.
```

It also adds the conditions for the other selected rules, including the stock minimum from our example.

**Technical work:**

- Create `rulecast/planning/compiler.py` with `compile_rules(model, resolved_rules, data)`.
- Initially, translate the existing resolver requirements: `line_max` into purchase limits, `end_stock_min` into stock minimums, and spending `sum` requirements into bounds on selected purchase costs. Include each supported exception rather than discarding it.
- Add constraints through `model.cp_model.add(...)`. For a prohibited purchase variable, the actual call is `model.cp_model.add(quantity == 0)`.
- Add reusable handlers as we support more rule types. If a rule or combination has no implementation, return an explicit problem; never skip it silently.

**Output:** One complete model containing the basic conditions and all applicable user rules.

**Why:** This is the missing connection. CP-SAT will receive these conditions when we pass it the model.

The closure translation must work for any selected supplier and weeks. We write that general code once; OpenAI supplies structured rule data rather than executable code.

### Step 6: Run CP-SAT and verify its answer

Pass the complete model to CP-SAT. It searches for purchase quantities that respect all the conditions together while minimizing the cost formula. Our code extracts its chosen quantities into the purchase list.

Then simulate that list: calculate deliveries, stock, unserved demand, and costs, and check every applicable rule.

**Example:** Confirm that the returned list contains no Wiszelka purchases placed in weeks 4-6 and that the existing stock minimum is still satisfied. Verify the basic delivery, minimum-quantity, and capacity conditions too.

**Technical work:**

- Edit the existing `solve(model)` in `challenge/planner/planner.py` to retain distinct statuses instead of returning the same `None` for every unsuccessful outcome. Keep using OR-Tools' existing `CpSolver`; update its callers to handle those results.
- Create `rulecast/planning/verification.py` with `verify_plan(data, orders, resolved_rules)`. Recalculate arrivals, stock, unserved demand, costs, and compliance from the extracted orders, following the official checker definitions.
- In `engine.py`, call `build_model()`, `compile_rules()`, `solve()`, and then `verify_plan()` in that order. Return the candidate only when verification succeeds.
- Add focused tests in `tests/test_planning_engine.py`, starting with a closure that changes a controlled baseline and a case that proves no valid plan exists.

**Output:** A verified candidate plan, or a specific result explaining why we cannot offer one. Approval and publication happen afterward, as described below.

**Why:** CP-SAT solves the conditions we encoded. Verification helps detect a mistake in our translation before presenting the result as correct.

## 5. What happens before and after approval?

We recommend calculating and verifying a **candidate plan** before approval, while continuing to show the old approved plan.

```text
New rule -> prepare and verify candidate -> ask for approval
                                                |
                                                v
                            activate the rule and publish the candidate
```

If the data or rules changed while calculating, the candidate must be checked against the new state before publication.

**Service changes:** In `challenge/service_skeleton/server.py`, replace the unfinished planning path with the new Engine call. Update `handle_message()` to pass the interpreted/resolved proposal into candidate calculation and keep the verified result pending. Update `handle_approve()` to activate the matching rules and publish that candidate together. `GET /plan` must read only the approved plan, and `State.reset()` must clear pending candidates too. These connections are additional application work; creating `engine.py` alone does not complete them.

If information is missing or the rules conflict, keep the current plan and explain the problem. A search timeout must not be presented as proof that the rule is impossible.

## 6. Why implement it this way?

- **Reuse what works:** the starter already models purchases, deliveries, stock, and costs.
- **Keep responsibilities clear:** the Engine organizes, the Compiler translates, and CP-SAT calculates.
- **Support new combinations:** general rule types can be reused with different products, suppliers, weeks, and limits.
- **Follow the challenge:** rules are stored as data, previous rules stay active, and changes only become live after approval.
- **Check real results:** explanations use calculated purchases and costs.

Start by connecting one supplier closure from the resolver to a verified plan. Then add stock minimums, spending limits, the remaining official rule types, and data changes. Extend the resolver and Compiler together where support is missing.

**We are extending our Planner engine and its integration with CP-SAT. We are not rewriting the CP-SAT algorithm.**

## Sources and current code

- [Challenge brief](../challenge/challenge.pdf): rules as data, approval, reproducibility, and expected behavior.
- [ANALYSIS.md](ANALYSIS.md): sections 4.6, 5.2, and 8 explain the starter's missing capabilities.
- [Official interface](../challenge/INTERFACE.md): proposal, approval, and plan behavior.
- [Current planner](../challenge/planner/planner.py): `load_data()`, `build_model()`, and `solve()`.
- [Current server](../challenge/service_skeleton/server.py): `calculate_plan()` and the missing rule-application step.
