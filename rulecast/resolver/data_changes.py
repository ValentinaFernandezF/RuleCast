"""Resolve supported changes to planning inputs."""

from .models import Context, ResolvedRule
from .translate import resolve_scope, resolve_weeks


def resolve_data_change(rule, catalog, fingerprint):
    ctx = Context(catalog, rule.get("draft_key"), tuple(rule.get("source_refs", ())))
    ids = resolve_scope(rule["scope"], ctx)
    weeks = resolve_weeks(rule["time"], ctx)
    if ids is None or weeks is None:
        return None, tuple(ctx.problems)
    change = rule["change"]
    field = change["field"]
    supported = {"lane_price", "warehouse_capacity", "warehouse_demand", "lane_lead_time_weeks",
                 "lane_min_order_quantity", "supplier_product_lane"}
    if field not in supported:
        ctx.fail("unsupported_rule", f"Unsupported data field: {field}.", "change.field")
    global_fields = {"lane_lead_time_weeks", "lane_min_order_quantity", "supplier_product_lane"}
    if field in global_fields and tuple(weeks) != catalog.weeks:
        ctx.fail("unsupported_rule", f"{field} currently requires the full planning horizon.", "time")
    if field.startswith("lane_") or field == "supplier_product_lane":
        if set(ids["warehouses"]) != set(catalog.warehouses):
            ctx.fail("unsupported_rule", "Supplier/product values cannot vary by warehouse.", "scope")
    if field == "supplier_product_lane" and (len(ids["products"]) != 1 or len(ids["suppliers"]) != 1):
        ctx.fail("invalid_draft", "A new lane needs exactly one supplier and one product.", "scope")
    if field == "supplier_product_lane" and change["operation"] != "add":
        ctx.fail("invalid_draft", "A new lane requires the add operation.", "change")
    if field in {"warehouse_capacity", "warehouse_demand"} and set(ids["suppliers"]) != set(catalog.suppliers):
        ctx.fail("unsupported_rule", "Warehouse data changes cannot be limited to suppliers.", "scope")
    if field == "warehouse_capacity" and set(ids["products"]) != set(catalog.products):
        ctx.fail("unsupported_rule", "Warehouse capacity applies to all products together.", "scope.products")
    basis = "stock_week" if field in {"warehouse_capacity", "warehouse_demand"} else "order_week"
    if rule["time"]["basis"] != basis:
        ctx.fail("unsupported_rule", f"{field} requires {basis} timing.", "time.basis")
    if ctx.problems:
        return None, tuple(ctx.problems)
    return ResolvedRule(rule["draft_key"], "data_change", f"Change {field} in weeks {list(weeks)}.",
                        {key: sorted(value) for key, value in ids.items()}, weeks,
                        ({"type": "data_change", "change": dict(change)},), (), ctx.source_refs,
                        rule, fingerprint), ()


def resolve_fact(fact, catalog):
    import math
    if not isinstance(fact, dict):
        raise ValueError("A confirmed fact must be an object.")
    fields = {
        "supplier.country": ("Supplier", "Country", ("supplier",), "text"),
        "lane.price": ("Supplier_Product", "Price", ("supplier", "product"), "number"),
        "lane.lead_time_weeks": ("Supplier_Product", "LeadTimeWeeks", ("supplier", "product"), "integer"),
        "lane.min_order_quantity": ("Supplier_Product", "MinOrderQuantity", ("supplier", "product"), "integer"),
        "product.shelf_life_days": ("Product", "ShelfLifeDays", ("product",), "integer"),
        "warehouse.capacity": ("Warehouse", "Capacity", ("warehouse",), "integer"),
    }
    if fact.get("field") not in fields or fact.get("scope") != "current_case" or not fact.get("source_refs"):
        raise ValueError("A supported current-case fact with evidence is required.")
    table, column, dimensions, kind = fields[fact["field"]]
    entities = fact.get("entities", [])
    if (not isinstance(entities, (list, tuple)) or len(entities) != len(dimensions)
            or any(not isinstance(e, dict) or not isinstance(e.get("name"), str) or not e["name"].strip()
                   for e in entities)
            or {e.get("entity_type") for e in entities} != set(dimensions)):
        raise ValueError(f"{fact['field']} requires entities {dimensions}.")
    ids = []
    for dimension in dimensions:
        entity = next(e for e in entities if e["entity_type"] == dimension)
        mapping = {"supplier": catalog.suppliers, "product": catalog.products,
                   "warehouse": catalog.warehouses}[dimension]
        hits = [key for key, row in mapping.items()
                if row["name"].casefold() == entity["name"].strip().casefold()]
        if len(hits) != 1:
            raise ValueError(f"Unknown or ambiguous {dimension}: {entity['name']}.")
        ids.append(hits[0])
    value = fact.get("value")
    if kind == "text":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("A country must be a nonempty string.")
    elif (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
          or value <= 0 or (kind == "integer" and value != int(value))):
        raise ValueError(f"Invalid confirmed value for {fact['field']}.")
    return table, tuple(ids), column, int(value) if kind == "integer" else value
