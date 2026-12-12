"""Serve the planner chat, dashboard, and challenge API. Run with python -m rulecast.server."""

from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
import time
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import traceback
from urllib.parse import parse_qs, urlsplit

from rulecast.agent.configuration import load_local_environment
from rulecast.message import handle_message
from rulecast.reply import ReplyWriter, plan_change
from rulecast.resolver import Catalog
from rulecast.resolver.models import rule_intent
from rulecast.solving import basic_plan, explain, plan_changes, summary
from rulecast.store import ConversationStore, PlanStore, RuleStore
from rulecast.store.rules import DuplicateRuleError

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).resolve().parents[1] / "challenge" / "data" / "db.sqlite"))
PORT = int(os.environ.get("PORT", "8000"))
WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY_BYTES = 50 * 1024 * 1024
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8", ".woff2": "font/woff2"}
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
                "SELECT sp.ProductId, sp.SupplierId, s.Name, s.Country, sp.Price, sp.LeadTimeWeeks, sp.MinOrderQuantity "
                "FROM Supplier_Product sp JOIN Supplier s ON s.Id = sp.SupplierId ORDER BY sp.SupplierId"):
            products[row["ProductId"]]["lanes"].append({
                "supplier_id": row["SupplierId"], "supplier": row["Name"], "country": row["Country"], "price": row["Price"],
                "lead_time_weeks": row["LeadTimeWeeks"], "min_order_quantity": row["MinOrderQuantity"]})
    return {"weeks": weeks, "warehouses": warehouses, "products": list(products.values())}


def _public(plan: dict, *, details: bool = False) -> dict:
    result = {"orders": plan["orders"], "explanation": plan.get("explanation", "")}
    if details:
        result.update(cost=plan.get("cost"), changes=plan.get("changes"))
    return result


class ProposalUnavailable(ValueError):
    """A browser tried to approve a proposal that is no longer available."""


def _tracing():
    """(client, step) with Langfuse when its keys are set, else (None, None): tracing stays off by default."""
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


def _call_tracer(step):
    """trace(name, data, session): one trace per call, one session per case (from /reset to /reset)."""
    from langfuse import get_client, propagate_attributes

    @contextmanager
    def trace(name, data, session):
        with step(name, data) as span, propagate_attributes(session_id=session, trace_name=name, tags=["server"]):
            yield span
        get_client().flush()
    return trace


class Service:
    def __init__(self, database_path: Path, write_replies: bool = False):
        self.db = str(database_path)
        self.rules, self.conversation, self.plans = RuleStore(self.db), ConversationStore(self.db), PlanStore(self.db)
        self.basic = None  # Computed on first use; serving the dashboard does not require a plan.
        self.basic_lock = threading.Lock()
        self.catalog = Catalog.load(self.db)  # names for the plan summaries in the traces
        self.client, self.step = _tracing()
        self.tracer = _call_tracer(self.step) if self.step else None
        self.writer = ReplyWriter(self.client) if write_replies else None  # model-written texts (main() turns it on)
        self.session, self.turn = time.strftime("server-%Y%m%d-%H%M%S"), 0

    def trace(self, name: str, data: dict):
        if self.tracer is None:
            return nullcontext(_Quiet())
        self.turn += name == "message"
        return self.tracer(f"T{self.turn} {name}", data, self.session)

    def plan(self) -> dict:
        published = self.plans.published()
        if published is not None:
            return published
        if self.basic is None:
            with self.basic_lock:
                published = self.plans.published()
                if published is not None:
                    return published
                if self.basic is None:
                    self.basic = basic_plan(self.db)
        return self.plans.published() or self.basic

    def reset(self) -> dict:
        """Rules, answers, candidate and published plan go; the kit tables are never written, so the data stays."""
        self.rules.reset()
        self.conversation.reset()
        self.plans.reset()
        self.session, self.turn = time.strftime("case-%Y%m%d-%H%M%S"), 0
        return {"status": "ok"}

    def message(self, body: dict, *, details: bool = False) -> dict:
        files = body.get("files")
        names = [f.get("name") for f in files if isinstance(f, dict)] if isinstance(files, list) else []
        with self.trace("message", {"text": body.get("text"), "files": names}) as span:
            current = self.plans.published() or self.basic
            result = handle_message(body, database_path=self.db, client=self.client, step=self.step, solve=True,
                                    current_plan=current, writer=self.writer, interactive=details)
            span.update(output=result.reply)
        if result.reply["type"] == "proposal":
            self.plans.save_candidate(result.change_set, result.plan)
            if details:
                additions = [r.summary for r in result.resolution.adds]
                removals = [f"Remove {r.rule_id}: {r.summary}" for r in result.resolution.removes]
                return {**result.reply, "proposal_id": result.change_set, "summary": additions + removals,
                        "order_count": len(result.plan["orders"]), "cost": result.plan["cost"]}
        if details and result.resolution is not None:
            duplicate = next((p for p in result.resolution.problems if p.code == "already_active"), None)
            if duplicate is not None:
                return {**result.reply, "code": duplicate.code, "text": duplicate.message}
        return result.reply

    def approve(self, *, details: bool = False, proposal_id: int | None = None) -> dict:
        pending = self.rules.pending_id()
        with self.trace("approve", {"pending_change_set": pending}) as span:
            if proposal_id is not None and pending != proposal_id:
                span.update(output={"published": False, "reason": "stale proposal"})
                raise ProposalUnavailable("This proposal is no longer pending. Use the latest proposal.")
            if pending is None:
                span.update(output={"published": False})
                return {**_public(self.plan(), details=details),
                        "explanation": "Nothing was waiting for approval; the plan is unchanged."}
            candidate = self.plans.candidate(pending)
            if candidate is None:
                span.update(output={"published": False, "reason": "no candidate plan"})
                if proposal_id is not None:
                    raise ProposalUnavailable("No plan is ready for this proposal. Send the request again.")
                return {**_public(self.plan(), details=details),
                        "explanation": "No plan is ready for this proposal. Send the request again."}
            # Browser approval publishes the verified candidate without waiting for a baseline solve.
            previous = (self.plans.published() or self.basic) if details else self.plan()
            summaries = {r.rule_id: r.summary for r in self.rules.list_active()}
            try:
                change = self.rules.approve()
            except DuplicateRuleError as error:
                span.update(output={"published": False, "reason": "duplicate rule"})
                raise ProposalUnavailable(str(error)) from error
            added = [f"{r.rule_id}: {r.summary}" for r in self.rules.list_active() if r.rule_id in change.added]
            removed = [f"{i} ({summaries.get(i, '')})" for i in change.removed]
            candidate["explanation"] = explain(candidate, previous, added, removed)
            if previous is not None:
                candidate["changes"] = plan_changes(candidate, previous)
            if self.writer is not None and not details:
                candidate["explanation"] = self.writer.write("explanation", {
                    "activated_rules": added, "removed_rules": removed,
                    "plan_effect": plan_change(candidate, previous, self.catalog)}, candidate["explanation"])
            self.plans.publish(candidate)
            if self.tracer:
                span.update(output={"published": True, "activated": added, "removed": removed,
                                    "active_rules": [r.rule_id for r in self.rules.list_active()],
                                    "plan_before": summary(previous, self.catalog) if previous is not None else None,
                                    "plan_after": summary(candidate, self.catalog),
                                    "explanation": candidate["explanation"]})
            return _public(candidate, details=details)

    def active_rules(self, *, details: bool = False) -> dict:
        active = self.rules.list_active()
        if details:
            groups = []
            for rule in active:
                intent = rule_intent(rule.draft_rule)
                existing = next((entry for key, entry in groups if key == intent), None)
                if existing is None:
                    groups.append((intent, {"rule_id": rule.rule_id, "rule_ids": [rule.rule_id], "summary": rule.summary}))
                else:
                    existing["rule_ids"].append(rule.rule_id)
            return {"rules": [entry for _, entry in groups]}
        return {"rules": [{"rule_id": r.rule_id, "summary": r.summary, "family": getattr(r.resolved_rule, "family", None),
                           "applied_defaults": list(getattr(r.resolved_rule, "applied_defaults", ())),
                           "check_types": sorted({c["type"] for c in getattr(r.resolved_rule, "checks", ())}),
                           "planner_text": r.planner_text, "draft_rule": r.draft_rule}
                          for r in active]}


class _Quiet:
    def update(self, **_):
        pass


SERVICE: Service | None = None


class Handler(BaseHTTPRequestHandler):
    def reply(self, body: dict, status: int = 200) -> None:
        self.send_payload(json.dumps(body).encode(), "application/json", status)

    def send_payload(self, payload: bytes, content_type: str, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # A client can leave while a plan is being calculated.
            self.close_connection = True

    def static(self, name: str) -> None:
        path = (WEB_DIR / name).resolve()
        if path.parent != WEB_DIR or path.suffix not in CONTENT_TYPES or not path.is_file():
            self.reply({"error": "unknown path"}, 404)
            return
        self.send_payload(path.read_bytes(), CONTENT_TYPES[path.suffix])

    def do_GET(self) -> None:
        target = urlsplit(self.path)
        path = target.path
        if path == "/health":
            return self.reply({"status": "ok"})
        if path in ("/", "/index.html"):
            return self.static("index.html")
        if path.startswith("/web/"):
            return self.static(path[len("/web/"):])
        if path == "/data":
            return self.run(lambda: dashboard_data(SERVICE.db), lock=False)
        details = parse_qs(target.query).get("details") == ["1"]
        if path == "/plan":
            return self.run(lambda: _public(SERVICE.plan(), details=details), lock=False)
        routes = {"/rules": lambda: SERVICE.active_rules(details=details)}
        self.run(routes.get(path))

    def do_POST(self) -> None:
        target = urlsplit(self.path)
        path = target.path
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
        details = parse_qs(target.query).get("details") == ["1"]
        proposal_id = body.get("proposal_id")
        if path == "/approve" and "proposal_id" in body and (type(proposal_id) is not int or proposal_id < 1):
            return self.reply({"error": "Invalid proposal ID."}, 400)
        routes = {"/reset": SERVICE.reset, "/message": lambda: SERVICE.message(body, details=details),
                  "/approve": lambda: SERVICE.approve(details=details, proposal_id=proposal_id)}
        self.run(routes.get(path), message=path == "/message")

    def run(self, route, message: bool = False, *, lock: bool = True) -> None:
        if route is None:
            return self.reply({"error": "unknown path"}, 404)
        with (LOCK if lock else nullcontext()):
            try:
                body, status = route(), 200
            except ProposalUnavailable as error:
                body, status = {"error": str(error)}, 409
            except Exception as error:
                traceback.print_exc()
                if message:
                    body, status = {"type": "question", "text": f"Something went wrong ({type(error).__name__}: "
                                                               f"{error}). Please send it again."}, 200
                else:
                    body, status = {"error": f"{type(error).__name__}: {error}"}, 500
        self.reply(body, status)

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
    global SERVICE
    load_local_environment()  # a local .env, never overriding the environment (the image has no .env)
    port = int(os.environ.get("PORT", PORT))
    SERVICE = Service(Path(os.environ.get("DB_PATH", DB_PATH)), write_replies=True)
    with ThreadingHTTPServer(("0.0.0.0", port), Handler) as http:
        print(f"RuleCast ready on http://localhost:{http.server_port}/", flush=True)
        http.serve_forever()


if __name__ == "__main__":
    main()
