"""RuleCast HTTP server: the six calls of challenge/INTERFACE.md plus the planner chat page.

PLACEHOLDER: /message reads attachments with the real Stage 1 code (intake and
file reader), but its reply is made up by simple keyword rules, not by OpenAI
and the resolver. /approve and /plan return an empty plan instead of solving.
Replace the parts marked PLACEHOLDER when the pipeline is connected.

    python -m rulecast.server          # from the repository root
    open http://localhost:8000/
"""

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import date, timedelta
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from rulecast.agent import InputIssue, prepare_message, read_attachments

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.environ.get("DB_PATH", ROOT / "challenge" / "data" / "db.sqlite"))
WEB_DIR = Path(__file__).resolve().parent / "web"
PORT = int(os.environ.get("PORT", "8000"))
MAX_BODY_BYTES = 50 * 1024 * 1024
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8"}


class State:
    """Everything the placeholder remembers between calls (in memory only)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.rules = []
        self.pending = None
        self.plan = {"orders": [], "explanation": "Basic plan (placeholder: no orders are calculated yet)."}


STATE = State()


@lru_cache(maxsize=1)
def dashboard_data() -> dict:
    """Read-only view of the kit data for the dashboard: weeks, products, stock, forecast, lanes."""
    with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        settings = connection.execute("SELECT PlanningStart, PlanningWeeks FROM Settings").fetchone()
        start = date.fromisoformat(settings["PlanningStart"])
        weeks = [{"week": w, "monday": (start + timedelta(weeks=w - 1)).isoformat()}
                 for w in range(1, settings["PlanningWeeks"] + 1)]
        warehouses = [dict(row) for row in connection.execute("SELECT Id, Name, Capacity FROM Warehouse ORDER BY Id")]
        suppliers = {row["Id"]: dict(row) for row in connection.execute("SELECT Id, Name, Country FROM Supplier")}
        products = {row["Id"]: {**dict(row), "stock": {}, "forecast": {}, "lanes": []} for row in connection.execute(
            "SELECT Id, SKU, Name, Category, ShelfLifeDays FROM Product ORDER BY Id")}
        for row in connection.execute("SELECT ProductId, WarehouseId, Quantity FROM Stock"):
            products[row["ProductId"]]["stock"][row["WarehouseId"]] = row["Quantity"]
        for product in products.values():
            product["forecast"] = {w["Id"]: [0] * len(weeks) for w in warehouses}
        for row in connection.execute(
                "SELECT f.ProductId, r.WarehouseId, f.Week, SUM(f.Quantity) AS Quantity "
                "FROM Forecast f JOIN Retailer r ON r.Id = f.RetailerId GROUP BY 1, 2, 3"):
            products[row["ProductId"]]["forecast"][row["WarehouseId"]][row["Week"] - 1] = row["Quantity"]
        for row in connection.execute(
                "SELECT SupplierId, ProductId, Price, LeadTimeWeeks, MinOrderQuantity FROM Supplier_Product"):
            supplier = suppliers[row["SupplierId"]]
            products[row["ProductId"]]["lanes"].append({
                "supplier": supplier["Name"], "country": supplier["Country"], "price": row["Price"],
                "lead_time_weeks": row["LeadTimeWeeks"], "min_order_quantity": row["MinOrderQuantity"]})
    return {"weeks": weeks, "warehouses": warehouses, "products": list(products.values())}


def _evidence_summary(read) -> str:
    """Describe what Stage 1 extracted, per file."""
    if not read.prepared.files:
        return ""
    lines = []
    for index, attachment in enumerate(read.prepared.files, start=1):
        chunks = [c for c in read.chunks if c.source.attachment_index == index]
        issues = [i for i in read.issues if i.source.attachment_index == index]
        if chunks:
            kinds = sorted({c.source.location.split(":")[0] for c in chunks})
            pieces = "piece" if len(chunks) == 1 else "pieces"
            lines.append(f"- {attachment.name}: read {len(chunks)} {pieces} ({', '.join(kinds)}).")
        for issue in issues:
            lines.append(f"- {attachment.name}: {issue.message}")
    return "Attachments:\n" + "\n".join(lines)


def _placeholder_reply(text: str, read) -> dict:
    """PLACEHOLDER for interpreter + resolver: keyword rules that show each reply type."""
    lowered = text.lower()
    if "90 days" in lowered:
        return {"type": "decline",
                "text": "I cannot apply this rule: the warehouse capacity cannot hold 90 days of stock "
                        "for every product."}
    if "thailand" in lowered or "mekoralis" in lowered:
        return {"type": "data_gap",
                "text": "The country of Mekoralis Trading is missing in the data. Which country is it in?"}
    if "?" in text and len(text) < 120:
        return {"type": "question",
                "text": "Which products and which warehouses should this rule apply to?"}
    summary = text.strip() or "the rules in the attached files"
    return {"type": "proposal",
            "text": f"I understood: {summary}\nApprove to activate this rule."}


def handle_message(body: dict) -> dict:
    prepared = prepare_message(body)
    if isinstance(prepared, InputIssue):
        return {"type": "question", "text": prepared.message}
    read = read_attachments(prepared)
    reply = _placeholder_reply(prepared.text, read)
    evidence = _evidence_summary(read)
    if evidence:
        reply["text"] += "\n\n" + evidence
    with STATE.lock:
        STATE.pending = ({"rule": prepared.text.strip() or "Rules from attached files",
                          "files": [f.name for f in prepared.files]}
                         if reply["type"] == "proposal" else None)
    return reply


def handle_approve() -> dict:
    with STATE.lock:
        if STATE.pending is not None:
            rule = {"rule_id": f"R{len(STATE.rules) + 1}", **STATE.pending}
            STATE.rules.append(rule)
            STATE.pending = None
            # PLACEHOLDER: compile the active rules into CP-SAT and solve here.
            STATE.plan = {"orders": [],
                          "explanation": f"Rule {rule['rule_id']} is active ({len(STATE.rules)} active in total). "
                                         "(Placeholder: the plan is not recalculated yet.)"}
        return STATE.plan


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
        if path.parent != WEB_DIR or not path.is_file():
            self.reply({"error": "unknown path"}, 404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/health":
            self.reply({"status": "ok"})
        elif path == "/plan":
            with STATE.lock:
                self.reply(STATE.plan)
        elif path == "/rules":
            with STATE.lock:
                self.reply({"rules": list(STATE.rules)})
        elif path == "/data":
            self.reply(dashboard_data())
        elif path in ("/", "/index.html"):
            self.static("index.html")
        elif path.startswith("/web/"):
            self.static(path[len("/web/"):])
        else:
            self.reply({"error": "unknown path"}, 404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self.reply({"error": "body too large"}, 413)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self.reply({"error": "body is not JSON"}, 400)
            return
        if self.path == "/reset":
            with STATE.lock:
                STATE.reset()
            self.reply({"status": "ok"})
        elif self.path == "/message":
            self.reply(handle_message(body))
        elif self.path == "/approve":
            self.reply(handle_approve())
        else:
            self.reply({"error": "unknown path"}, 404)

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
    print(f"RuleCast (placeholder) ready on http://localhost:{PORT}/", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
