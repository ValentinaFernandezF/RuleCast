"""Serve the planner chat, dashboard, and challenge API. Run with python -m rulecast.server."""

from contextlib import closing, nullcontext
from datetime import date, timedelta
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import traceback

from rulecast.agent.configuration import load_local_environment
from rulecast.message import handle_message
from rulecast.plans import basic_plan, explain
from rulecast.store import ConversationStore, PlanStore, RuleStore

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).resolve().parents[1] / "challenge" / "data" / "db.sqlite"))
PORT = int(os.environ.get("PORT", "8000"))
WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY_BYTES = 50 * 1024 * 1024
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8"}
LOCK = threading.Lock()  # one call at a time: the stores and the candidate plan belong to one conversation


def dashboard_data(database_path: str) -> dict:
    """Read the base planning data from the same database as the service."""
    uri = Path(database_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        settings = connection.execute("SELECT PlanningStart, PlanningWeeks FROM Settings").fetchone()
        start = date.fromisoformat(settings["PlanningStart"])
        weeks = [{"week": w, "monday": (start + timedelta(weeks=w - 1)).isoformat()}
                 for w in range(1, settings["PlanningWeeks"] + 1)]
        warehouses = [dict(row) for row in connection.execute("SELECT Id, Name, Capacity FROM Warehouse ORDER BY Id")]
        products = {row["Id"]: {**dict(row), "stock": {},
                                "forecast": {w["Id"]: [0] * len(weeks) for w in warehouses}, "lanes": []}
                    for row in connection.execute(
                        "SELECT Id, SKU, Name, Category, ShelfLifeDays FROM Product ORDER BY Id")}
        for row in connection.execute("SELECT ProductId, WarehouseId, Quantity FROM Stock"):
            products[row["ProductId"]]["stock"][row["WarehouseId"]] = row["Quantity"]
        for row in connection.execute(
                "SELECT f.ProductId, r.WarehouseId, f.Week, SUM(f.Quantity) AS Quantity "
                "FROM Forecast f JOIN Retailer r ON r.Id = f.RetailerId "
                "WHERE f.Week BETWEEN 1 AND ? GROUP BY 1, 2, 3", (len(weeks),)):
            products[row["ProductId"]]["forecast"][row["WarehouseId"]][row["Week"] - 1] = row["Quantity"]
        for row in connection.execute(
                "SELECT sp.ProductId, s.Name, s.Country, sp.Price, sp.LeadTimeWeeks, sp.MinOrderQuantity "
                "FROM Supplier_Product sp JOIN Supplier s ON s.Id = sp.SupplierId ORDER BY sp.SupplierId"):
            products[row["ProductId"]]["lanes"].append({
                "supplier": row["Name"], "country": row["Country"], "price": row["Price"],
                "lead_time_weeks": row["LeadTimeWeeks"], "min_order_quantity": row["MinOrderQuantity"]})
    return {"weeks": weeks, "warehouses": warehouses, "products": list(products.values())}


def _public(plan: dict) -> dict:
    return {"orders": plan["orders"], "explanation": plan.get("explanation", "")}


def _tracing():
    """(client, step) with Langfuse when its keys are set, else (None, no-op): tracing stays off by default."""
    if not (os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")):
        return None, None
    try:
        from langfuse import get_client
        from langfuse.openai import OpenAI
    except ImportError:
        return None, None
    langfuse = get_client()
    return OpenAI(timeout=60.0, max_retries=1), (
        lambda name, data: langfuse.start_as_current_observation(as_type="span", name=name, input=data))


class Service:
    def __init__(self, database_path: Path):
        self.db = str(database_path)
        self.rules, self.conversation, self.plans = RuleStore(self.db), ConversationStore(self.db), PlanStore(self.db)
        self.basic = None  # Computed on first use; serving the dashboard does not require a plan.
        self.client, self.step = _tracing()

    def plan(self) -> dict:
        published = self.plans.published()
        if published is not None:
            return published
        if self.basic is None:
            self.basic = basic_plan(self.db)
        return self.basic

    def reset(self) -> dict:
        """Rules, answers, candidate and published plan go; the kit tables are never written, so the data stays."""
        self.rules.reset()
        self.conversation.reset()
        self.plans.reset()
        return {"status": "ok"}

    def message(self, body: dict) -> dict:
        step = self.step or (lambda name, data: nullcontext(_Quiet()))
        files = body.get("files")
        names = [f.get("name") for f in files if isinstance(f, dict)] if isinstance(files, list) else []
        with step("message", {"text": body.get("text"), "files": names}):
            result = handle_message(body, database_path=self.db, client=self.client, step=self.step, solve=True)
        if result.reply["type"] == "proposal":
            self.plans.save_candidate(result.change_set, result.plan)
        return result.reply

    def approve(self) -> dict:
        pending = self.rules.pending_id()
        if pending is None:
            return {**_public(self.plan()), "explanation": "Nothing was waiting for approval; the plan is unchanged."}
        candidate, previous = self.plans.candidate(pending), self.plan()
        if candidate is None:
            return {**_public(previous), "explanation": "No plan is ready for this proposal. Send the request again."}
        summaries = {r.rule_id: r.summary for r in self.rules.list_active()}
        change = self.rules.approve()
        added = [f"{r.rule_id}: {r.summary}" for r in self.rules.list_active() if r.rule_id in change.added]
        candidate["explanation"] = explain(candidate, previous, added,
                                           [f"{i} ({summaries.get(i, '')})" for i in change.removed])
        self.plans.publish(candidate)
        return _public(candidate)

    def active_rules(self) -> dict:
        return {"rules": [{"rule_id": r.rule_id, "summary": r.summary, "family": getattr(r.resolved_rule, "family", None),
                           "applied_defaults": list(getattr(r.resolved_rule, "applied_defaults", ())),
                           "check_types": sorted({c["type"] for c in getattr(r.resolved_rule, "checks", ())}),
                           "planner_text": r.planner_text, "draft_rule": r.draft_rule}
                          for r in self.rules.list_active()]}


class _Quiet:
    def update(self, **_):
        pass


SERVICE: Service | None = None


class Handler(BaseHTTPRequestHandler):
    def reply(self, body: dict, status: int = 200) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def static(self, name: str) -> None:
        path = (WEB_DIR / name).resolve()
        if path.parent != WEB_DIR or path.suffix not in CONTENT_TYPES or not path.is_file():
            self.reply({"error": "unknown path"}, 404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES[path.suffix])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/health":
            return self.reply({"status": "ok"})
        if path in ("/", "/index.html"):
            return self.static("index.html")
        if path.startswith("/web/"):
            return self.static(path[len("/web/"):])
        if path == "/data":
            return self.run(lambda: dashboard_data(SERVICE.db), lock=False)
        routes = {"/plan": lambda: _public(SERVICE.plan()), "/rules": SERVICE.active_rules}
        self.run(routes.get(path))

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        if path not in ("/message", "/approve", "/reset"):
            return self.reply({"error": "unknown path"}, 404)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                raise ValueError
        except ValueError:
            return self.reply({"error": "invalid Content-Length"}, 400)
        if length > MAX_BODY_BYTES:
            return self.reply({"error": "body too large"}, 413)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.reply({"error": "body is not JSON"}, 400)
        if not isinstance(body, dict):
            return self.reply({"error": "body must be a JSON object"}, 400)
        routes = {"/reset": SERVICE.reset, "/message": lambda: SERVICE.message(body), "/approve": SERVICE.approve}
        self.run(routes.get(path), message=path == "/message")

    def run(self, route, message: bool = False, *, lock: bool = True) -> None:
        if route is None:
            return self.reply({"error": "unknown path"}, 404)
        with (LOCK if lock else nullcontext()):
            try:
                return self.reply(route())
            except Exception as error:
                traceback.print_exc()
                if message:
                    return self.reply({"type": "question", "text": f"Something went wrong ({type(error).__name__}: "
                                                                   f"{error}). Please send it again."})
                return self.reply({"error": f"{type(error).__name__}: {error}"}, 500)

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
    global SERVICE
    load_local_environment()  # a local .env, never overriding the environment (the image has no .env)
    port = int(os.environ.get("PORT", PORT))
    SERVICE = Service(Path(os.environ.get("DB_PATH", DB_PATH)))
    with ThreadingHTTPServer(("0.0.0.0", port), Handler) as http:
        print(f"RuleCast ready on http://localhost:{http.server_port}/", flush=True)
        http.serve_forever()


if __name__ == "__main__":
    main()
