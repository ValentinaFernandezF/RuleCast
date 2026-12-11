"""A minimal system that speaks the interface of the final test.

It has no AI. It declines each rule and always returns the basic plan. Use it
to see the interface work, then replace the parts marked with TODO.

    python service_skeleton/server.py

It needs the planning program (planner/planner.py) and its requirements.
"""

import json
import os
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / "planner"))
import planner  # noqa: E402

DB_PATH = Path(os.environ.get("DB_PATH", KIT / "data" / "db.sqlite"))
# The original data, so that a reset can restore it.
ORIGINAL_DB_PATH = DB_PATH.with_suffix(".original.sqlite")
PORT = int(os.environ.get("PORT", "8000"))


class State:
    """All that the system remembers between calls."""

    def __init__(self):
        self.rules = []
        self.pending_proposal = None
        self.plan = None
        self.basic_plan = None

    def reset(self):
        shutil.copyfile(ORIGINAL_DB_PATH, DB_PATH)
        self.rules, self.pending_proposal = [], None
        # The plan without rules is always the same, so calculate it only one time.
        if self.basic_plan is None:
            self.basic_plan = calculate_plan(self.rules)
        self.plan = self.basic_plan


def calculate_plan(rules: list) -> dict:
    data = planner.load_data(str(DB_PATH))
    model = planner.build_model(data)
    # TODO: apply each active rule to the model. Rules are data: do not write code for one rule here.
    result = planner.solve(model)
    return {"orders": result["orders"], "explanation": f"Basic plan with {len(rules)} active rules."}


def handle_message(state: State, text: str, files: list) -> dict:
    # TODO: understand the rule, check it against the data and the active rules,
    # then answer with a proposal, a question, a data_gap or a decline.
    state.pending_proposal = None
    return {"type": "decline", "text": "This skeleton cannot learn rules yet."}


def handle_approve(state: State) -> dict:
    if state.pending_proposal is not None:
        state.rules.append(state.pending_proposal)
        state.pending_proposal = None
        state.plan = calculate_plan(state.rules)
    return state.plan


STATE = State()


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
            self.reply({"status": "ok"})
        elif self.path == "/plan":
            self.reply(STATE.plan)
        elif self.path == "/rules":
            self.reply({"rules": STATE.rules})
        else:
            self.reply({"error": "unknown path"}, 404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/reset":
            STATE.reset()
            self.reply({"status": "ok"})
        elif self.path == "/message":
            self.reply(handle_message(STATE, body.get("text", ""), body.get("files", [])))
        elif self.path == "/approve":
            self.reply(handle_approve(STATE))
        else:
            self.reply({"error": "unknown path"}, 404)

    def log_message(self, format: str, *arguments) -> None:
        print(f"{self.command} {self.path}", flush=True)


def main() -> None:
    if not ORIGINAL_DB_PATH.exists():
        shutil.copyfile(DB_PATH, ORIGINAL_DB_PATH)
    print("Calculating the basic plan ...", flush=True)
    STATE.reset()
    print(f"Ready on port {PORT}.", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
