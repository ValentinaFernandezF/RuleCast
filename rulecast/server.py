"""The HTTP service of the final test (challenge/INTERFACE.md): python -m rulecast.server (docs/MESSAGE.md §6)."""

from contextlib import nullcontext
import json
import os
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
LOCK = threading.Lock()  # one call at a time: the stores and the candidate plan belong to one conversation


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
        self.basic = basic_plan(self.db)  # the plan without rules, computed once
        self.client, self.step = _tracing()

    def plan(self) -> dict:
        return self.plans.published() or self.basic

    def reset(self) -> dict:
        """Rules, answers, candidate and published plan go; the kit tables are never written, so the data stays."""
        self.rules.reset()
        self.conversation.reset()
        self.plans.reset()
        return {"status": "ok"}

    def message(self, body: dict) -> dict:
        step = self.step or (lambda name, data: nullcontext(_Quiet()))
        with step("message", {"text": body.get("text"), "files": [f.get("name") for f in body.get("files") or []]}):
            result = handle_message(body, database_path=self.db, client=self.client, step=self.step, solve=True)
        if result.reply["type"] == "proposal":
            self.plans.save_candidate(result.change_set, result.plan)
        return result.reply

    def approve(self) -> dict:
        pending = self.rules.pending_id()
        if pending is None:
            return {**_public(self.plan()), "explanation": "Nothing was waiting for approval; the plan is unchanged."}
        candidate, previous = self.plans.candidate(pending), self.plan()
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

<<<<<<< HEAD
    def do_GET(self) -> None:
        if self.path == "/health":
            return self.reply({"status": "ok"})
        routes = {"/plan": lambda: _public(SERVICE.plan()), "/rules": SERVICE.active_rules}
        self.run(routes.get(self.path))

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = {}
        routes = {"/reset": SERVICE.reset, "/message": lambda: SERVICE.message(body), "/approve": SERVICE.approve}
        self.run(routes.get(self.path), message=self.path == "/message")

    def run(self, route, message: bool = False) -> None:
        if route is None:
            return self.reply({"error": "unknown path"}, 404)
        with LOCK:
            try:
                return self.reply(route())
            except Exception as error:  # a failed call costs the rest of the case; answer within the interface
                traceback.print_exc()
                if message:
                    return self.reply({"type": "question", "text": f"Something went wrong ({type(error).__name__}: "
                                                                   f"{error}). Please send it again."})
                return self.reply({"error": f"{type(error).__name__}: {error}"}, 500)
=======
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
>>>>>>> origin/feature/planner-chat

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
<<<<<<< HEAD
    global SERVICE
    load_local_environment()  # a local .env, never overriding the environment (the image has no .env)
    print("Calculating the basic plan ...", flush=True)
    SERVICE = Service(DB_PATH)
    print(f"Ready on port {PORT}.", flush=True)
=======
    print(f"RuleCast (placeholder) ready on http://localhost:{PORT}/", flush=True)
>>>>>>> origin/feature/planner-chat
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
