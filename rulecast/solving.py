"""Solving: solve a candidate with its rules, verify it with the kit checker, find conflicts, explain and summarize a plan (docs/MESSAGE.md §6)."""

from pathlib import Path
import sys
import threading
from time import perf_counter

from ortools.sat.python import cp_model

from rulecast.planning import RuleCompilationError, build_candidate_model, compile_rules
from rulecast.resolver.catalog import planner
from rulecast.resolver.models import DECLINE, QUESTION, Problem

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "challenge" / "tests"))
import checker  # noqa: E402

FEASIBILITY_SECONDS = 15.0  # one feasibility-only run of the conflict search
CONFLICT_BUDGET_SECONDS = 90.0  # all runs of one conflict search together
BASIC_PLAN_SECONDS = 90.0
SOLVE_WORK = 120.0  # deterministic time of a solve with rules (the kit's default is 60)
SOLVE_SECONDS = 110.0  # wall-clock cap of that solve: model call + solve + conflict search stay under 300 s
STALL_SECONDS = 30.0  # stop that solve early when no better plan was found for this long


def _plan(result: dict, data, orders_check: dict, text: str = "") -> dict:
    return {"orders": result["orders"], "cost": orders_check["cost"], "status": result["status"],
            "seconds": result["seconds"], "explanation": text,
            "cost_parts": {k: round(v, 2) for k, v in orders_check["cost_parts"].items()},
            "lost_sales_units": orders_check["lost_sales_units"]}


def summary(plan: dict, catalog) -> dict:
    """A plan at a glance (for tracing): lines per order week, orders and units per supplier, cost parts."""
    weeks, suppliers = {}, {}
    for line in plan["orders"]:
        weeks[line["OrderWeek"]] = weeks.get(line["OrderWeek"], 0) + 1
        name = catalog.suppliers[line["SupplierId"]]["name"]
        entry = suppliers.setdefault(name, {"orders": set(), "lines": 0, "units": 0})
        entry["orders"].add((line["WarehouseId"], line["OrderWeek"]))
        entry["lines"] += 1
        entry["units"] += line["Quantity"]
    return {"order_lines": len(plan["orders"]), "cost": round(plan["cost"], 2), "cost_parts": plan.get("cost_parts"),
            "lost_sales_units": plan.get("lost_sales_units"), "solver": f"{plan.get('status')} {plan.get('seconds')} s",
            "lines_per_order_week": dict(sorted(weeks.items())),
            "suppliers": {name: {**v, "orders": len(v["orders"])} for name, v in sorted(suppliers.items())}}


def basic_plan(database_path) -> dict:
    """The plan without rules, bounded by elapsed as well as deterministic time."""
    data = planner.load_data(str(database_path))
    result = planner.solve(planner.build_model(data), wall_time_limit=BASIC_PLAN_SECONDS)
    if result is None:
        raise RuntimeError(f"No basic plan was found within the {BASIC_PLAN_SECONDS:g}-second limit.")
    verified = checker.check_plan(checker.load_data(str(database_path)), result["orders"])
    return _plan(result, data, verified, f"Basic plan without rules: {len(result['orders'])} order lines, "
                                         f"cost {verified['cost']:,.2f} euros.")


def data_changes(base, effective) -> dict:
    """The checker's data_changes (checker.apply_changes) that turn the base data into the effective data."""
    changes = {key: [] for key in ("lane", "price", "lead_time", "min_order_quantity", "demand", "capacity")}
    for (s, p), lane in effective.lanes.items():
        old = base.lanes.get((s, p))
        if old is None:
            changes["lane"].append({"supplier": s, "product": p, "price": lane["price"],
                                    "lead_time_weeks": lane["lead_time_weeks"],
                                    "min_order_quantity": lane["min_order_quantity"]})
            continue
        if lane["price"] != old["price"]:
            changes["price"].append({"supplier": s, "product": p, "price": lane["price"]})
        if lane["lead_time_weeks"] != old["lead_time_weeks"]:
            changes["lead_time"].append({"supplier": s, "product": p, "lead_time_weeks": lane["lead_time_weeks"]})
        if lane["min_order_quantity"] != old["min_order_quantity"]:
            changes["min_order_quantity"].append({"supplier": s, "product": p,
                                                  "min_order_quantity": lane["min_order_quantity"]})
    for (s, p, week), price in effective.price_by_week.items():
        if price != base.price_in_week(s, p, week):
            changes["price"].append({"supplier": s, "product": p, "price": price, "weeks": [week]})
    for (p, w, week), quantity in effective.demand.items():
        if quantity != base.demand.get((p, w, week), 0):
            changes["demand"].append({"product": p, "warehouse": w, "week": week, "quantity": quantity})
    for (w, week), capacity in effective.capacity_by_week.items():
        if capacity != base.capacity_in_week(w, week):
            changes["capacity"].append({"warehouse": w, "week": week, "capacity": capacity})
    return {key: value for key, value in changes.items() if value}


def _checker_rules(rules) -> list[dict]:
    return [{"rule": rule.rule_id or f"new:{rule.draft_rule['draft_key']}", "description": rule.summary,
             "checks": [c for c in rule.resolved_rule.checks if c["type"] != "data_change"]} for rule in rules]


def _changes(database_path, candidate) -> dict:
    return data_changes(planner.load_data(str(database_path)), candidate.prepared_data)


def verify(database_path, candidate, orders: list) -> dict:
    """checker.check_plan on the effective data with every kept and new rule."""
    return checker.check_plan(checker.load_data(str(database_path)), orders, _checker_rules(candidate.rules),
                              _changes(database_path, candidate))


def _unchanged(candidate, database_path, orders: list) -> dict | None:
    """The plan in force, if a new solve cannot be cheaper: rules are only added (none removed or replaced), the data
    is unchanged, and that plan already passes the plan check with every kept and new rule (docs/MESSAGE.md §6)."""
    if candidate.removed_rule_ids or _changes(database_path, candidate):
        return None
    verified = verify(database_path, candidate, orders)
    if verified["basic_violations"] or not all(rule["obeyed"] for rule in verified["rules"].values()):
        return None
    return _plan({"orders": orders, "status": "UNCHANGED", "seconds": 0.0}, candidate.prepared_data, verified)


def _feasible(candidate, rules) -> str:
    """Feasibility only (no objective), same reproducible settings as planner.solve."""
    model = planner.build_model(candidate.prepared_data)
    compile_rules(model, rules, candidate.prepared_data)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 1
    solver.parameters.max_time_in_seconds = FEASIBILITY_SECONDS
    return solver.status_name(solver.solve(model.cp_model))


def _conflict(candidate) -> tuple[Problem, ...]:
    """Describe a combination that CP-SAT has already proved infeasible."""
    new = [r for r in candidate.rules if r.origin == "proposed"]
    active = [r for r in candidate.rules if r.origin == "active"]
    names = "; ".join(r.summary for r in new)
    if not active or _feasible(candidate, new) == "INFEASIBLE":
        return (Problem("impossible_rule", DECLINE, f"No plan can satisfy this rule: {names}"),)
    started, involved = perf_counter(), []
    for rule in active:
        if perf_counter() - started > CONFLICT_BUDGET_SECONDS:
            break
        if _feasible(candidate, [*new, rule]) == "INFEASIBLE":
            involved.append(rule)
    involved = involved or active  # only the combination conflicts: name all of them
    ids = tuple(r.rule_id for r in involved)
    return (Problem("rule_conflict", QUESTION, f"No plan can satisfy this rule ({names}) together with the active "
                                               f"rule{'s' if len(ids) > 1 else ''} {', '.join(ids)}. Which one "
                                               "should change?", entity={"type": "rule", "name": ids[0]},
                    candidates=tuple(f"{r.rule_id}: {r.summary}" for r in involved), affected=ids),)


def _hint(model, orders: list) -> None:
    """Start the search from a known plan (the published one): after a small change most lines stay."""
    known = {(o["SupplierId"], o["ProductId"], o["WarehouseId"], o["OrderWeek"]): o["Quantity"] for o in orders}
    for key, quantity in model.quantity.items():
        model.cp_model.add_hint(quantity, known.get(key, 0))
        model.cp_model.add_hint(model.line_ordered[key], known.get(key, 0) > 0)


class _StallStop(cp_model.CpSolverSolutionCallback):
    """Stops the search when no better plan came for STALL_SECONDS; before the first plan only the caps apply."""

    def __init__(self):
        super().__init__()
        self.last = None  # perf_counter() of the last better plan
        self.done = threading.Event()

    def on_solution_callback(self) -> None:
        self.last = perf_counter()

    def watch(self) -> None:
        while not self.done.wait(1.0):
            if self.last is not None and perf_counter() - self.last > STALL_SECONDS:
                self.stop_search()
                return


def _solve(model) -> dict:
    stall = _StallStop()
    watcher = threading.Thread(target=stall.watch, daemon=True)
    watcher.start()
    try:
        return planner.solve_with_status(model, SOLVE_WORK, wall_time_limit=SOLVE_SECONDS, solution_callback=stall)
    finally:
        stall.done.set()
        watcher.join()


def solve_candidate(candidate, database_path, hint: list | None = None) -> tuple[tuple[Problem, ...], dict | None]:
    """(problems, plan) for a proposal: compile, keep the plan in force (hint) if it stays the best, else solve from
    it and verify; a plan is returned only without problems."""
    try:
        model = build_candidate_model(candidate)
    except RuleCompilationError as error:
        return (Problem("unsupported_rule", DECLINE, f"I cannot apply this kind of rule yet: {error}"),), None
    if hint:
        if kept := _unchanged(candidate, database_path, hint):
            return (), kept
        _hint(model, hint)
    result = _solve(model)
    if result["status"] == "INFEASIBLE":
        return _conflict(candidate), None
    if result["status"] == "MODEL_INVALID":
        return (Problem("invalid_plan_model", DECLINE, "The planning model is invalid, so no plan was proposed."),), None
    if "orders" not in result:
        return (Problem("no_plan", DECLINE, "I did not find a verified plan within the available time. "
                        "The rule may still be feasible."),), None
    verified = verify(database_path, candidate, result["orders"])
    broken = {name: rule for name, rule in verified["rules"].items() if not rule["obeyed"]}
    if verified["basic_violations"] or broken:
        details = verified["basic_violations"][:3] + [f"{name}: {r['violations'][:2]}" for name, r in broken.items()]
        return (Problem("plan_check_failed", DECLINE, "The calculated plan does not pass the plan check, so I do not "
                                                      f"propose it: {'; '.join(map(str, details))}",
                        value={"cost": verified["cost"], "status": result["status"], "seconds": result["seconds"]}),
                ), None
    return (), _plan(result, candidate.prepared_data, verified)


def plan_changes(new: dict, old: dict) -> dict:
    """Compare quantities for the same supplier, product, warehouse and order week."""
    fields = ("SupplierId", "ProductId", "WarehouseId", "OrderWeek")

    def quantities(plan):
        result = {}
        for order in plan["orders"]:
            key = tuple(order[field] for field in fields)
            result[key] = result.get(key, 0) + order["Quantity"]
        return result

    before, after = quantities(old), quantities(new)
    lines = [{**dict(zip(fields, key)), "before": before.get(key, 0), "after": after.get(key, 0)}
             for key in sorted(before.keys() | after.keys(), key=lambda key: (key[3], *key[:3]))
             if before.get(key, 0) != after.get(key, 0)]
    return {"cost_delta": round(new["cost"] - old["cost"], 2), "orders": lines}


def explain(new: dict, old: dict | None, added: list[str], removed: list[str]) -> str:
    """What changed and which rule caused it."""
    lines = [f"Activated: {'; '.join(rule.rstrip('.') for rule in added)}." if added else "",
             f"Removed: {', '.join(removed)}." if removed else ""]
    if old is None:
        lines.append(f"{len(new['orders'])} order lines. Plan cost: €{new['cost']:,.2f}.")
        return "\n".join(line for line in lines if line)
    difference = round(new["cost"] - old["cost"], 2)
    cost_change = (f"up €{difference:,.2f}" if difference > 0 else
                   f"down €{abs(difference):,.2f}" if difference < 0 else "unchanged")
    lines.append(f"Order lines: {len(old['orders'])} → {len(new['orders'])}. "
                 f"Plan cost: €{new['cost']:,.2f} ({cost_change}).")
    return "\n".join(line for line in lines if line)
