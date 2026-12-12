"""Exercise the merged dashboard and planning routes on one HTTP server."""

from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from resolver_helpers import DB, her_draft
from rulecast import server
from rulecast.resolver import Catalog, resolve


class ServerTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        database = Path(folder.name) / "scenario.sqlite"
        shutil.copyfile(DB, database)
        basic = {"orders": [], "cost": 100, "explanation": "Basic plan."}
        self.basic_plan = self.enterContext(patch.object(server, "basic_plan", return_value=basic))
        with patch.object(server, "_tracing", return_value=(None, None)):
            self.service = server.Service(database)
        self.service.reset()
        self.enterContext(patch.object(server, "SERVICE", self.service))
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(http.server_close)
        thread = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        self.connection = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
        self.port = http.server_port
        self.addCleanup(self.connection.close)

    def request(self, method, path, body=None):
        self.connection.request(method, path, json.dumps(body) if body is not None else None)
        response = self.connection.getresponse()
        return response.status, response.getheader("Content-Type"), response.read()

    def request_json(self, method, path, body=None):
        status, _, response = self.request(method, path, body)
        self.assertEqual(status, 200, response)
        return json.loads(response)

    def test_dashboard_and_chat_use_the_same_real_service(self):
        self.basic_plan.assert_not_called()
        status, headers, document = self.request("GET", "/")
        self.assertEqual((status, headers), (200, "text/html; charset=utf-8"))
        self.assertIn(b"/web/style.css", document)
        status, headers, _ = self.request("GET", "/web/app.js?v=1")
        self.assertEqual((status, headers), (200, "text/javascript; charset=utf-8"))
        dashboard = self.request_json("GET", "/data")
        self.assertEqual(len(dashboard["weeks"]), 13)
        self.assertTrue(dashboard["products"][0]["lanes"])
        self.assertEqual(self.request_json("GET", "/health"), {"status": "ok"})
        self.assertEqual(self.request("GET", "/web/../server.py")[0], 404)
        self.basic_plan.assert_not_called()

        before = self.request_json("GET", "/plan")
        order = {"SupplierId": 1, "ProductId": 1, "WarehouseId": 1, "OrderWeek": 1, "Quantity": 300}
        plan = {"orders": [order], "cost": 120}
        draft = SimpleNamespace(ok=True, draft=her_draft("ex-02 closure"))
        with patch("rulecast.message.interpret", return_value=draft), patch(
                "rulecast.solving.solve_candidate", return_value=((), plan)) as solve:
            proposal = self.request_json("POST", "/message", {"text": "No orders from Wiszelka in weeks 4–6."})
        solve.assert_called_once()
        self.assertEqual(solve.call_args.kwargs, {"hint": before["orders"]})
        self.assertEqual(proposal["type"], "proposal")
        self.assertEqual(self.request_json("GET", "/plan"), before)
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})

        approved = self.request_json("POST", "/approve")
        self.assertEqual(approved["orders"], [order])
        self.assertEqual(self.request_json("GET", "/plan"), approved)
        comparison = self.request_json("GET", "/plan?details=1")["changes"]
        self.assertEqual(comparison["cost_delta"], 20)
        self.assertEqual([(line["before"], line["after"]) for line in comparison["orders"]], [(0, 300)])
        self.assertEqual(self.request_json("GET", "/rules")["rules"][0]["rule_id"], "R1")
        self.assertEqual(self.request_json("POST", "/reset"), {"status": "ok"})
        self.assertEqual(self.request_json("GET", "/plan"), before)
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})
        self.basic_plan.assert_called_once_with(self.service.db)

    def test_dashboard_responds_while_the_first_plan_is_being_solved(self):
        started, finish = Event(), Event()
        statuses = []

        def delayed_plan(_):
            started.set()
            if not finish.wait(5):
                raise TimeoutError("The test did not release the baseline solve.")
            return {"orders": [], "cost": 100}

        def request_plan():
            conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
            try:
                conn.request("GET", "/plan")
                response = conn.getresponse()
                statuses.append(response.status)
                response.read()
            finally:
                conn.close()

        self.basic_plan.side_effect = delayed_plan
        worker = Thread(target=request_plan, daemon=True)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(self.request("GET", "/")[0], 200)
            self.assertEqual(self.request_json("GET", "/data")["weeks"][0]["week"], 1)
            self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})
            self.assertFalse(finish.is_set())
        finally:
            finish.set()
            worker.join(timeout=6)
        self.assertEqual(statuses, [200])
        self.request_json("GET", "/plan")
        self.basic_plan.assert_called_once_with(self.service.db)

    def test_disconnect_sending_plan_does_not_retry_or_discard_the_plan(self):
        end_headers = server.Handler.end_headers
        disconnected = Mock(side_effect=ConnectionAbortedError(10053, "Connection closed by client"))

        def drop_client(handler):
            end_headers(handler)
            handler.wfile.write = disconnected

        with (
            patch.object(server.Handler, "end_headers", autospec=True, side_effect=drop_client) as headers,
            patch.object(server.traceback, "print_exc") as traceback,
        ):
            with self.assertRaises(IncompleteRead):
                self.request("GET", "/plan?details=1")
            headers.assert_called_once()
            disconnected.assert_called_once()
            traceback.assert_not_called()

        self.assertEqual(self.request_json("GET", "/plan?details=1")["cost"], 100)
        self.assertEqual(self.request_json("GET", "/health"), {"status": "ok"})
        self.basic_plan.assert_called_once_with(self.service.db)

    def test_approval_without_matching_candidate_does_not_activate_the_rule(self):
        draft = her_draft("ex-02 closure")
        resolution = resolve(draft, Catalog.load(self.service.db))
        self.service.rules.add_pending(resolution)
        response = self.request_json("POST", "/approve")
        self.assertIn("No plan is ready", response["explanation"])
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})

    def test_chat_proposes_one_plan_and_approval_does_not_wait_for_a_baseline(self):
        order = {"SupplierId": 1, "ProductId": 1, "WarehouseId": 1, "OrderWeek": 1, "Quantity": 300}
        draft = SimpleNamespace(ok=True, draft=her_draft("ex-02 closure"))
        with patch("rulecast.message.interpret", return_value=draft), patch(
                "rulecast.solving.solve_candidate", return_value=((), {"orders": [order], "cost": 120})) as solve:
            reply = self.request_json("POST", "/message?details=1", {"text": "No Wiszelka orders in weeks 4–6."})
        solve.assert_called_once()
        self.assertEqual(solve.call_args.kwargs, {"hint": None})
        self.assertEqual(reply["order_count"], 1)
        self.assertEqual(reply["cost"], 120)
        self.assertNotIn("plan", reply)
        self.assertIsNone(self.service.plans.published())
        self.basic_plan.assert_not_called()
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})

        proposal_id = reply["proposal_id"]
        status, _, _ = self.request("POST", "/approve?details=1", {"proposal_id": proposal_id + 1})
        self.assertEqual(status, 409)
        self.assertIsNone(self.service.plans.published())
        self.basic_plan.assert_not_called()

        published = self.request_json("POST", "/approve?details=1", {"proposal_id": proposal_id})
        self.assertEqual(published["orders"], [order])
        self.assertIsNone(published["changes"])
        self.basic_plan.assert_not_called()
        self.assertEqual(published, self.request_json("GET", "/plan?details=1"))
        self.assertEqual(set(self.request_json("GET", "/plan")), {"orders", "explanation"})

    def test_identical_active_rules_are_grouped_and_cannot_be_proposed_again(self):
        draft = her_draft("ex-02 closure")
        resolution = resolve(draft, Catalog.load(self.service.db))
        self.service.rules.add_pending(resolution)
        self.service.rules.approve()
        legacy = self.service.rules.add_pending(resolution)
        # Simulate the duplicate left by an older version of the service.
        with closing(sqlite3.connect(self.service.db)) as connection, connection:
            connection.execute(
                "UPDATE rulecast_rule SET status='active', rule_id='R2' WHERE change_set=?", (legacy,))
            connection.execute("UPDATE rulecast_change_set SET status='approved' WHERE id=?", (legacy,))
        self.assertEqual(len(self.request_json("GET", "/rules")["rules"]), 2)
        groups = self.request_json("GET", "/rules?details=1")["rules"]
        self.assertEqual([group["rule_ids"] for group in groups], [["R1", "R2"]])
        with (
            patch("rulecast.message.interpret", return_value=SimpleNamespace(ok=True, draft=her_draft("ex-02 closure"))),
            patch("rulecast.solving.solve_candidate") as solve,
        ):
            reply = self.request_json("POST", "/message?details=1", {"text": "No Wiszelka orders in weeks 4–6."})
        self.assertEqual(reply["code"], "already_active")
        self.assertIsNone(self.service.rules.pending_id())
        solve.assert_not_called()

    def test_approval_rejects_an_identical_rule_without_publishing(self):
        draft = her_draft("ex-02 closure")
        resolution = resolve(draft, Catalog.load(self.service.db))
        self.service.rules.add_pending(resolution)
        self.service.rules.approve()
        previous = {"orders": [], "cost": 100}
        self.service.plans.publish(previous)

        draft["operations"][0]["rules"][0]["draft_key"] += "_copy"
        duplicate = resolve(draft, Catalog.load(self.service.db))
        pending = self.service.rules.add_pending(duplicate)
        self.service.plans.save_candidate(pending, {"orders": [], "cost": 200})
        status, _, body = self.request("POST", "/approve?details=1", {"proposal_id": pending})
        self.assertEqual(status, 409)
        self.assertIn("already active (R1)", json.loads(body)["error"])
        self.assertEqual([r.rule_id for r in self.service.rules.list_active()], ["R1"])
        self.assertEqual(self.service.plans.published(), previous)

    def test_chat_uses_the_full_search_and_does_not_propose_an_unknown_plan(self):
        draft = SimpleNamespace(ok=True, draft=her_draft("ex-02 closure"))
        with (
            patch("rulecast.message.interpret", return_value=draft) as interpret,
            patch("rulecast.solving.planner.solve_with_status", return_value={"status": "UNKNOWN"}) as solve,
            patch("rulecast.solving._conflict") as conflict,
        ):
            reply = self.request_json("POST", "/message?details=1", {"text": "No Wiszelka orders in weeks 4–6."})
        self.assertIn("may still be feasible", reply["text"])
        self.assertIsNone(self.service.rules.pending_id())
        solve.assert_called_once()
        self.assertEqual(solve.call_args.args[1], 120.0)
        self.assertEqual(solve.call_args.kwargs, {"wall_time_limit": 110.0})
        self.assertEqual(interpret.call_args.kwargs["max_retries"], 0)
        conflict.assert_not_called()
