"""Exercise the merged dashboard and planning routes on one HTTP server."""

from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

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
        self.assertEqual(proposal["type"], "proposal")
        self.assertEqual(self.request_json("GET", "/plan"), before)
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})

        approved = self.request_json("POST", "/approve")
        self.assertEqual(approved["orders"], [order])
        self.assertEqual(self.request_json("GET", "/plan"), approved)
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
            self.assertFalse(finish.is_set())
        finally:
            finish.set()
            worker.join(timeout=6)
        self.assertEqual(statuses, [200])
        self.request_json("GET", "/plan")
        self.basic_plan.assert_called_once_with(self.service.db)

    def test_approval_without_matching_candidate_does_not_activate_the_rule(self):
        draft = her_draft("ex-02 closure")
        resolution = resolve(draft, Catalog.load(self.service.db))
        self.service.rules.add_pending(resolution)
        response = self.request_json("POST", "/approve")
        self.assertIn("No plan is ready", response["explanation"])
        self.assertEqual(self.request_json("GET", "/rules"), {"rules": []})
