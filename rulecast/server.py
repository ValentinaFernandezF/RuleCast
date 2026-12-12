"""The HTTP service of the final test (challenge/INTERFACE.md): python -m rulecast.server (docs/MESSAGE.md §6)."""

from contextlib import contextmanager, nullcontext
import time
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import traceback

from rulecast.agent.configuration import load_local_environment
from rulecast.message import handle_message
from rulecast.solving import basic_plan, explain, summary
from rulecast.resolver import Catalog
from rulecast.store import ConversationStore, PlanStore, RuleStore

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).resolve().parents[1] / "challenge" / "data" / "db.sqlite"))
PORT = int(os.environ.get("PORT", "8000"))
LOCK = threading.Lock()  # one call at a time: the stores and the candidate plan belong to one conversation


def _public(plan: dict) -> dict:
    return {"orders": plan["orders"], "explanation": plan.get("explanation", "")}


def _tracing():
    """(client, step, trace) with Langfuse when its keys are set, else Nones: tracing stays off by default."""
    if not (os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")):
        return None, None, None
    try:
        from langfuse import get_client, propagate_attributes
        from langfuse.openai import OpenAI
    except ImportError:
        return None, None, None
    langfuse = get_client()
    step = lambda name, data: langfuse.start_as_current_observation(as_type="span", name=name, input=data)  # noqa: E731

    @contextmanager
    def trace(name, data, session):  # one trace per call, one session per case (from /reset to /reset)
        with step(name, data) as span, propagate_attributes(session_id=session, trace_name=name, tags=["server"]):
            yield span
        langfuse.flush()
    return OpenAI(timeout=60.0, max_retries=1), step, trace


class Service:
    def __init__(self, database_path: Path):
        self.db = str(database_path)
        self.rules, self.conversation, self.plans = RuleStore(self.db), ConversationStore(self.db), PlanStore(self.db)
        self.basic = basic_plan(self.db)  # the plan without rules, computed once
        self.catalog = Catalog.load(self.db)  # names for the plan summaries in the traces
        self.client, self.step, self.tracer = _tracing()
        self.session, self.turn = time.strftime("server-%Y%m%d-%H%M%S"), 0

    def trace(self, name: str, data: dict):
        if self.tracer is None:
            return nullcontext(_Quiet())
        self.turn += name == "message"
        return self.tracer(f"T{self.turn} {name}", data, self.session)

    def plan(self) -> dict:
        return self.plans.published() or self.basic

    def reset(self) -> dict:
        """Rules, answers, candidate and published plan go; the kit tables are never written, so the data stays."""
        self.rules.reset()
        self.conversation.reset()
        self.plans.reset()
        self.session, self.turn = time.strftime("case-%Y%m%d-%H%M%S"), 0
        return {"status": "ok"}

    def message(self, body: dict) -> dict:
        with self.trace("message", {"text": body.get("text"),
                                    "files": [f.get("name") for f in body.get("files") or []]}) as span:
            result = handle_message(body, database_path=self.db, client=self.client, step=self.step, solve=True)
            span.update(output=result.reply)
        if result.reply["type"] == "proposal":
            self.plans.save_candidate(result.change_set, result.plan)
        return result.reply

    def approve(self) -> dict:
        with self.trace("approve", {"pending_change_set": self.rules.pending_id()}) as span:
            pending = self.rules.pending_id()
            if pending is None:
                span.update(output={"published": False})
                return {**_public(self.plan()), "explanation": "Nothing was waiting for approval; the plan is unchanged."}
            candidate, previous = self.plans.candidate(pending), self.plan()
            summaries = {r.rule_id: r.summary for r in self.rules.list_active()}
            change = self.rules.approve()
            added = [f"{r.rule_id}: {r.summary}" for r in self.rules.list_active() if r.rule_id in change.added]
            removed = [f"{i} ({summaries.get(i, '')})" for i in change.removed]
            candidate["explanation"] = explain(candidate, previous, added, removed)
            self.plans.publish(candidate)
            span.update(output={"published": True, "activated": added, "removed": removed,
                                "active_rules": [r.rule_id for r in self.rules.list_active()],
                                "plan_before": summary(previous, self.catalog),
                                "plan_after": summary(candidate, self.catalog),
                                "explanation": candidate["explanation"]})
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

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
    global SERVICE
    load_local_environment()  # a local .env, never overriding the environment (the image has no .env)
    print("Calculating the basic plan ...", flush=True)
    SERVICE = Service(DB_PATH)
    print(f"Ready on port {PORT}.", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
