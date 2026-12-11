"""The test script: it plays the planner, talks to your system and scores it.

The final test uses this file with cases that you have not seen. It needs only
the Python standard library. Start your system, then run from the starter kit
folder:

    python tests/run_tests.py --url http://localhost:8000

INTERFACE.md describes the calls, the case files and the scoring.
"""

import argparse
import base64
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checker  # noqa: E402

REPLY_TYPES = ("proposal", "question", "decline", "data_gap")
MAX_QUESTIONS_PER_TURN = 2
MAX_RULES_CHARACTERS = 50000
MAX_REPLY_CHARACTERS = 20000
MAX_RULES_DEPTH = 100


class SystemError_(Exception):
    """The system under test did not answer as the interface requires."""


class Client:
    def __init__(self, url: str, timeout: float):
        self.url, self.timeout = url.rstrip("/"), timeout

    def call(self, method: str, path: str, body: dict | None = None, timeout: float | None = None) -> dict:
        request = urllib.request.Request(
            self.url + path, method=method,
            data=json.dumps(body if body is not None else {}).encode() if method == "POST" else None,
            headers={"Content-Type": "application/json"},
        )
        limit = timeout or self.timeout
        outcome = {}

        def fetch() -> None:
            try:
                with urllib.request.urlopen(request, timeout=limit) as response:
                    outcome["text"] = response.read().decode(errors="replace")
            except urllib.error.HTTPError as error:
                try:
                    body = error.read().decode(errors="replace")[:200]
                except Exception:
                    body = ""
                outcome["error"] = f"{method} {path} returned status {error.code}: {body}"
            except Exception as error:
                outcome["error"] = f"{method} {path} failed: {error}"

        # The socket timeout applies to each read only. A thread gives the whole call one time limit.
        worker = threading.Thread(target=fetch, daemon=True)
        worker.start()
        worker.join(limit)
        if worker.is_alive():
            raise SystemError_(f"{method} {path} took longer than {limit:g} seconds")
        if "error" in outcome:
            raise SystemError_(outcome["error"])
        text = outcome["text"]
        try:
            answer = json.loads(text) if text.strip() else {}
        except (ValueError, RecursionError) as error:
            raise SystemError_(f"{method} {path} did not return readable JSON: {text[:200]}") from error
        if not isinstance(answer, dict):
            raise SystemError_(f"{method} {path} must return a JSON object")
        return answer

    def message(self, text: str, files: list[dict]) -> dict:
        reply = self.call("POST", "/message", {"text": text, "files": files})
        if reply.get("type") not in REPLY_TYPES or not isinstance(reply.get("text"), str):
            raise SystemError_(f"POST /message must return a type of {REPLY_TYPES} and a text, got {str(reply)[:200]}")
        return {"type": reply["type"], "text": reply["text"][:MAX_REPLY_CHARACTERS]}

    def plan(self) -> list:
        orders = self.call("GET", "/plan").get("orders")
        if not isinstance(orders, list):
            raise SystemError_("GET /plan must return an 'orders' list")
        return orders


def same_plan(data: dict, first: list, second: list) -> bool:
    return checker.read_orders(data, first)[0] == checker.read_orders(data, second)[0]


def cost_score(cost: float, reference_cost: float, scoring: dict) -> float:
    """1 near the reference cost, then down to 0 in a straight line."""
    above = (cost - reference_cost) / reference_cost
    if above <= scoring["cost_full_until"] + 1e-9:
        return 1.0
    return max(0.0, 1 - (above - scoring["cost_full_until"]) / (scoring["cost_zero_from"] - scoring["cost_full_until"]))


DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")


def normalized(text: str) -> str:
    """Lower case, all dashes as "-", and "_" as a space (so that markdown and names like lead_time count)."""
    return text.lower().translate(DASHES).replace("_", " ")


def contains_word(text: str, word: str) -> bool:
    """The word or phrase appears as a whole word.

    Case does not matter. Between the parts of a phrase, any spaces, hyphens or
    underscores count ("lead time" matches "lead-time" and "lead_time"). The last word,
    if it has three or more characters and all of them are letters, may have one of the
    endings -s, -es, -d, -ed or -ing; a final e may be dropped before -ed or -ing, and a
    final y may become -ies ("price" matches "priced" and "pricing", "delivery" matches
    "deliveries"). Every other word must end where it ends in the word list: "week 1"
    does not match "week 10", and "TH" does not match "the". A word without any letter
    or digit matches nothing.
    """
    if not any(character.isalnum() for character in word):
        return False
    parts = [part for part in re.split(r"[\s\-]+", normalized(word)) if part]
    last = parts[-1]
    if len(last) >= 3 and last.isalpha():
        forms = [re.escape(last) + "(?:s|es|d|ed|ing)?"]
        if last.endswith("e"):
            forms.append(re.escape(last[:-1]) + "(?:ed|ing)")
        if last.endswith("y"):
            forms.append(re.escape(last[:-1]) + "ies")
        parts[-1] = "(?:" + "|".join(forms) + ")"
    else:
        parts[-1] = re.escape(last)
    phrase = r"[\s\-]+".join(re.escape(part) for part in parts[:-1]) + (r"[\s\-]+" if len(parts) > 1 else "") + parts[-1]
    return re.search(rf"(?<!\w){phrase}(?!\w)", normalized(text)) is not None


def contains_words(text: str, groups: list[list[str]]) -> bool:
    return all(any(contains_word(text, word) for word in group) for group in groups)


def score_plan(data: dict, orders: list, expected: dict, scoring: dict) -> tuple[float, dict]:
    """Points for a plan after an approval, and the details for the report."""
    result = checker.check_plan(data, orders, expected["rules"], expected["data_changes"])
    broken = [name for name, rule in result["rules"].items() if not rule["obeyed"]]
    details = {
        "cost": round(result["cost"], 2), "reference_cost": expected["reference_cost"],
        "basic_violations": result["basic_violations"], "broken_rules": broken,
        "violations": {name: result["rules"][name]["violations"] for name in broken},
    }
    if not result["valid"] or any(name in expected["new_rules"] for name in broken):
        return scoring["wrong_plan"], details
    obeyed_share = 1 - len(broken) / len(result["rules"]) if result["rules"] else 1.0
    points = scoring["rules_share"] * obeyed_share
    if not broken:
        details["cost_score"] = round(cost_score(result["cost"], expected["reference_cost"], scoring), 3)
        points += scoring["cost_share"] * details["cost_score"]
    return points, details


def score_guess(data: dict, orders: list, guess: dict, scoring: dict) -> tuple[float, bool, dict]:
    """Points for a proposal where the case expects a question: was the guess what the planner wanted?

    Right means: the plan obeys the basic constraints and all rules of the planner's prepared answer.
    The cost does not count here. A rule that needs a product to stay supplied checks its lost sales.
    """
    result = checker.check_plan(data, orders, guess["rules"], guess["data_changes"])
    right = result["valid"] and result["all_rules_obeyed"]
    broken = [name for name, rule in result["rules"].items() if not rule["obeyed"]]
    details = {
        "cost": round(result["cost"], 2), "basic_violations": result["basic_violations"], "broken_rules": broken,
        "violations": {name: result["rules"][name]["violations"] for name in broken},
    }
    return (0.0 if right else scoring["guess"]), right, details


def run_turn(client: Client, data: dict, turn: dict, documents: Path, plan_before: list, scoring: dict) -> dict:
    files = [
        {"name": name, "content_base64": base64.b64encode((documents / name).read_bytes()).decode()}
        for name in turn["files"]
    ]
    record = {"say": turn["say"], "expect": turn["expect"], "replies": [], "points": 0.0, "plan": plan_before}
    reply = client.message(turn["say"], files)
    record["replies"].append(reply)
    expects_proposal = "proposal" in turn["expect"]
    asked_without_need = False

    if expects_proposal:
        questions = 0
        while reply["type"] in ("question", "data_gap") and questions < MAX_QUESTIONS_PER_TURN:
            questions += 1
            if reply["type"] in turn["expect"] and turn.get("if_question") and contains_words(reply["text"], turn["mention"]):
                answer = turn["if_question"]
            else:
                asked_without_need = True
                answer = scoring["default_answer"]
            record["replies"].append({"planner": answer})
            reply = client.message(answer, [])
            record["replies"].append(reply)
        if reply["type"] != "proposal":
            record["outcome"] = f"no proposal: the system answered with '{reply['type']}' although the rule is clear and possible"
            return record
    elif reply["type"] != "proposal":
        if not same_plan(data, client.plan(), plan_before):
            record["outcome"] = "the plan changed without an approval"
            record["points"] = scoring["went_live_without_approval"]
        elif reply["type"] not in turn["expect"]:
            record["outcome"] = f"wrong reply type '{reply['type']}'"
        elif not contains_words(reply["text"], turn["mention"]):
            record["outcome"] = f"right reply type, but the text does not name the cause (one of {turn['mention']})"
            record["points"] = scoring["missing_words"]
        else:
            record["outcome"] = "as expected"
            record["points"] = 1.0
        record["asked"] = reply["type"] in ("question", "data_gap")
        return record

    # The system proposed a rule. The planner approves it, as the ground rules say.
    went_live_early = not same_plan(data, client.plan(), plan_before)
    approval = client.call("POST", "/approve")
    orders = approval.get("orders")
    if not isinstance(orders, list):
        orders = client.plan()
    record["plan"] = orders
    record["explanation"] = str(approval.get("explanation", ""))[:2000]
    record.update(read_rules(client, scoring))

    if expects_proposal:
        points, details = score_plan(data, orders, turn["after_approval"], scoring)
        record["details"] = details
        record["outcome"] = "plan correct" if points > 0 else "wrong plan"
        if asked_without_need:
            points = min(points, 0.0)
            record["outcome"] += ", after a question that was not necessary"
    elif "if_guessed" in turn:
        points, guessed_right, record["details"] = score_guess(data, orders, turn["if_guessed"], scoring)
        record["outcome"] = "proposal without the necessary question; the guess was " + ("right" if guessed_right else "wrong")
        record["guessed"] = True
    else:
        points = scoring["guess"]
        record["outcome"] = "proposal for a rule that needed a decline or a question"
        record["guessed"] = True
    if went_live_early:
        points = min(points, scoring["went_live_without_approval"])
        record["outcome"] += "; the plan changed before the approval"
    if not record["explanation"].strip():
        record["outcome"] += "; no explanation"
    record["points"] = points
    return record


def nesting_depth(value) -> int:
    """How deeply lists and objects are nested, counted without recursion."""
    deepest, waiting = 0, [(value, 1)]
    while waiting:
        item, depth = waiting.pop()
        if isinstance(item, (list, dict)):
            deepest = max(deepest, depth)
            waiting += [(child, depth + 1) for child in (item.values() if isinstance(item, dict) else item)]
    return deepest


def read_rules(client: Client, scoring: dict) -> dict:
    """The answer of GET /rules for the report. It gives no points, and a problem with it changes nothing else."""
    try:
        answer = client.call("GET", "/rules", timeout=scoring["rules_timeout_seconds"])
        rules = answer.get("rules")
        record = {} if isinstance(rules, list) else {"rules_error": "GET /rules must return a 'rules' list"}
        text = json.dumps(rules if isinstance(rules, list) else answer)
        if len(text) > MAX_RULES_CHARACTERS:
            record["rules_error"] = f"the answer has {len(text)} characters; the report keeps the first {MAX_RULES_CHARACTERS}"
            record["rules"] = text[:MAX_RULES_CHARACTERS]
            return record
        stored = json.loads(text)
        if nesting_depth(stored) > MAX_RULES_DEPTH:
            record["rules_error"] = f"the answer is nested deeper than {MAX_RULES_DEPTH} levels; the report keeps it as text"
            stored = text
        record["rules"] = stored
        return record
    except Exception as error:  # noqa: BLE001 - this call never changes the points
        return {"rules_error": f"{type(error).__name__}: {str(error)[:500]}"}


NOT_RUN_LATE = "not run: the time limit for all cases was reached"


def not_run(case: dict, outcome: str) -> list[dict]:
    return [{"say": turn["say"], "points": 0.0, "outcome": outcome} for turn in case["turns"]]


def run_case(client: Client, data: dict, case: dict, documents: Path, scoring: dict, deadline: float | None = None) -> dict:
    result = {"id": case["id"], "level": case["level"], "title": case["title"], "turns": []}
    if deadline is not None and time.monotonic() > deadline:
        result["turns"] = not_run(case, NOT_RUN_LATE)
        return result
    try:
        client.call("POST", "/reset")
        plan = client.plan()
    except Exception as error:  # noqa: BLE001
        result["error"] = str(error)[:500]
        result["turns"] = not_run(case, "not run: the case could not start")
        return result
    previous = None
    for turn in case["turns"]:
        if turn["answers_previous"] and previous is not None and previous.get("guessed"):
            record = {"say": turn["say"], "points": 0.0, "outcome": "skipped: the system did not ask, so the planner did not answer"}
        elif result.get("error"):
            record = {"say": turn["say"], "points": 0.0, "outcome": "not run: an earlier call of this case failed"}
        elif deadline is not None and time.monotonic() > deadline:
            record = {"say": turn["say"], "points": 0.0, "outcome": NOT_RUN_LATE}
        else:
            try:
                record = run_turn(client, data, turn, documents, plan, scoring)
                plan = record.pop("plan")
            except SystemError_ as error:
                result["error"] = str(error)
                record = {"say": turn["say"], "points": 0.0, "outcome": f"error: {error}"}
            except Exception as error:  # noqa: BLE001 - any other problem with an answer ends only this case
                result["error"] = f"the answer could not be processed: {type(error).__name__}: {str(error)[:200]}"
                record = {"say": turn["say"], "points": 0.0, "outcome": f"error: {result['error']}"}
        result["turns"].append(record)
        previous = record
    return result


def summarize(results: list[dict], scoring: dict) -> dict:
    levels = {}
    for result in results:
        level = levels.setdefault(str(result["level"]), {"points": 0.0, "turns": 0})
        level["points"] += sum(turn["points"] for turn in result["turns"])
        level["turns"] += len(result["turns"])
    main = [level for name, level in levels.items() if name != "long"]
    main_turns = sum(level["turns"] for level in main)
    main_score = max(0.0, sum(level["points"] for level in main) / main_turns) if main_turns else 0.0
    summary = {"levels": levels, "main_score": round(main_score, 4), "score": round(main_score, 4)}
    if "long" in levels:
        long_score = max(0.0, levels["long"]["points"] / levels["long"]["turns"])
        weight = scoring["long_case_weight"]
        summary["long_score"] = round(long_score, 4)
        summary["score"] = round((1 - weight) * main_score + weight * long_score, 4)
    return summary


def running_order(cases: list[dict]) -> list[dict]:
    """The cases in rounds: the first case of each level, then the second, and so on. The long case comes first.

    So when a time limit stops the test, the cases that were not run come from all levels, not from one.
    """
    levels = {}
    for case in sorted(cases, key=lambda case: case["id"]):
        levels.setdefault(str(case["level"]), []).append(case)
    names = sorted(levels, key=lambda name: (name != "long", name))
    order = []
    for position in range(max((len(group) for group in levels.values()), default=0)):
        order += [levels[name][position] for name in names if position < len(levels[name])]
    return order


def run_all(url: str, cases_folder: Path, database: Path, only: set[str] | None = None, core_only: bool = False,
            timeout: float | None = None, log=print, max_minutes: float | None = None) -> dict:
    """Run the cases and score them. max_minutes: a time limit for all cases together (the final test sets one)."""
    scoring = json.loads((Path(__file__).resolve().parent / "scoring.json").read_text())
    client = Client(url, timeout or scoring["timeout_seconds"])
    deadline = time.monotonic() + 60 * max_minutes if max_minutes else None
    data = checker.load_data(str(database))
    documents = cases_folder.parent / "documents"
    results = []
    selected = [
        case for case in (json.loads(path.read_text()) for path in sorted(cases_folder.glob("*.json")))
        if not (only and case["id"] not in only) and not (core_only and not case.get("core"))
    ]
    for case in running_order(selected):
        started = time.monotonic()
        result = run_case(client, data, case, documents, scoring, deadline)
        result["seconds"] = round(time.monotonic() - started, 1)
        results.append(result)
        log(f"{case['id']}  level {case['level']}  {case['title']}  ({result['seconds']} s)")
        for number, turn in enumerate(result["turns"], 1):
            log(f"   turn {number}: {turn['points']:+.2f}  {turn['outcome']}")
        if result.get("error"):
            log(f"   ERROR: {result['error']}")
    summary = summarize(results, scoring)
    late = [turn for result in results for turn in result["turns"] if turn["outcome"] == NOT_RUN_LATE]
    summary["turns_not_run"] = sum(1 for result in results for turn in result["turns"] if turn["outcome"].startswith("not run"))
    if max_minutes:
        summary["time_limit_minutes"] = max_minutes
        summary["time_limit_reached"] = bool(late)
        if late:
            log(f"TIME LIMIT of {max_minutes:g} minutes reached: {len(late)} turns were not run and got 0 points.")
    return {"summary": summary, "cases": results}


def write_report(path: Path, report: dict) -> str | None:
    """Write the report. If a part cannot be written, keep at least the summary.

    Returns None, or the reason why only the summary was written.
    """
    problem = None
    try:
        text = json.dumps(report, indent=1)
    except (RecursionError, ValueError, TypeError) as error:
        problem = f"the full report could not be written: {type(error).__name__}"
        text = json.dumps({"summary": report["summary"], "error": problem}, indent=1)
    Path(path).write_text(text)
    return problem


def main() -> None:
    kit = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Run your system on test cases and score it.")
    parser.add_argument("--url", default="http://localhost:8000", help="where your system listens")
    parser.add_argument("--cases", default=str(kit / "examples" / "cases"), help="folder with case files")
    parser.add_argument("--db", default=str(kit / "data" / "db.sqlite"), help="path of the database")
    parser.add_argument("--only", default="", help="comma-separated case ids, for example ex-01,ex-04")
    parser.add_argument("--report", default="report.json", help="where to write the full report")
    parser.add_argument("--max-minutes", type=float, default=None, help="time limit for all cases together, as in the final test")
    arguments = parser.parse_args()
    report = run_all(arguments.url, Path(arguments.cases), Path(arguments.db), set(filter(None, arguments.only.split(","))),
                     max_minutes=arguments.max_minutes)
    problem = write_report(Path(arguments.report), report)
    if problem:
        print(f"WARNING: {problem}. {arguments.report} has only the summary.")
    print()
    for level, numbers in sorted(report["summary"]["levels"].items()):
        print(f"Level {level}: {numbers['points']:.2f} of {numbers['turns']} points")
    print(f"Score: {100 * report['summary']['score']:.1f}%   (full report in {arguments.report})")


if __name__ == "__main__":
    main()
