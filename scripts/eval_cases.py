"""Run example cases through handle_message (intake -> ... -> reply) with the real model, approve each proposal,
and compare the active rules after each turn with after_approval.rules of the case file. Questions are answered
like challenge/tests/run_tests.py does; non-proposal turns are scored with its contains_words.

Usage (repo root):  challenge/.venv/Scripts/python scripts/eval_cases.py [--cases ex-01 ex-02] [--model NAME]
Every turn is traced to Langfuse (session = run id + case, score `checks_match`) unless --no-langfuse.
--save writes the per-turn details (including the model's draft) to scripts/eval_results/<run>.json.
--show prints the resolver output per turn; --keep-db DIR keeps each case's database with its rulecast_* tables."""

import argparse
import base64
from contextlib import closing, nullcontext
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
KIT = ROOT / "challenge"

from rulecast.agent.configuration import load_local_environment  # noqa: E402
from rulecast.message import handle_message, kept_rules  # noqa: E402
from rulecast.resolver import Catalog, Resolution  # noqa: E402
from rulecast.store import RuleStore  # noqa: E402
sys.path.insert(0, str(KIT / "tests"))
from run_tests import MAX_QUESTIONS_PER_TURN, contains_words  # noqa: E402

DEFAULT_ANSWER = json.loads((KIT / "tests" / "scoring.json").read_text(encoding="utf-8"))["default_answer"]

LEVEL_1_2 = ["ex-01", "ex-02", "ex-03", "ex-04", "ex-05", "ex-06", "ex-07", "ex-08", "ex-09", "ex-10", "ex-11", "ex-12", "ex-13", "ex-14", "ex-15", "ex-16", "ex-17"]


def effective(checks: list[dict]) -> dict:
    """Plan-relevant content of a set of checks; rules split differently but with equal limits compare equal."""
    floors, caps, sums = {}, set(), []
    for check in checks:
        if check["type"] == "end_stock_min":
            for p, w, k, units in check["items"]:
                floors[p, w, k] = max(floors.get((p, w, k), 0), units)
        elif check["type"] == "line_max":
            caps |= {tuple(item) for item in check["items"]}
        else:
            sums.append(json.dumps(check, sort_keys=True))
    return {"end_stock_min": floors, "line_max": caps, "other": sorted(sums)}


def same_exact(got: list[list[dict]], want: list[list[dict]]) -> bool:
    if len(got) != len(want):
        return False
    for mine, theirs in zip(got, want):
        if [c["type"] for c in mine] != [c["type"] for c in theirs]:
            return False
        for a, b in zip(mine, theirs):
            if "items" in b and sorted(map(tuple, a["items"])) != sorted(map(tuple, b["items"])):
                return False
            if "items" not in b and a != b:
                return False
    return True


def attachments(names: list[str]) -> list[dict]:
    folder = KIT / "examples" / "documents"
    return [{"name": n, "content_base64": base64.b64encode((folder / n).read_bytes()).decode()} for n in names]


def all_rules(db) -> list[dict]:
    """Every stored rule with its status (active, replaced, removed, ...), read-only, for the store step."""
    with closing(sqlite3.connect(db)) as connection:
        rows = connection.execute("SELECT rule_id, status, summary, replaces, replaced_by FROM rulecast_rule ORDER BY row")
        return [{"rule_id": r[0], "status": r[1], "summary": r[2], "replaces": json.loads(r[3]), "replaced_by": r[4]}
                for r in rows]


def resolver_view(resolution) -> dict:
    """What the resolver produced, without the copied draft rule."""
    return {
        "ok": resolution.ok,
        "adds": [{"draft_key": r.draft_key, "family": r.family, "summary": r.summary, "scope_ids": r.scope_ids,
                  "weeks": list(r.weeks), "applied_defaults": list(r.applied_defaults),
                  "checks": [dict(c, item_count=len(c["items"])) if "items" in c else c for c in r.checks]}
                 for r in resolution.adds],
        "removes": [{"rule_id": r.rule_id, "matched_by": r.matched_by, "summary": r.summary} for r in resolution.removes],
        "problems": [{"code": p.code, "reply_type": p.reply_type, "message": p.message, "field": p.field,
                      "candidates": list(p.candidates)} for p in resolution.problems],
    }


def show(view: dict, rules: list[dict]) -> None:
    for add in view["adds"]:
        print(f"    + {add['family']}: {add['summary']}")
        for default in add["applied_defaults"]:
            print(f"        default: {default}")
        for check in add["checks"]:
            items = check.get("items")
            sample = f"{check['item_count']} items, first: {items[:3]}" if items is not None else json.dumps(check)
            print(f"        {check['type']}: {sample}")
    for removal in view["removes"]:
        print(f"    - remove {removal['rule_id']} ({removal['matched_by']}): {removal['summary']}")
    for problem in view["problems"]:
        print(f"    ! {problem['code']} ({problem['reply_type']}): {problem['message']}")
    for rule in rules:
        print(f"    store {rule['rule_id']} [{rule['status']}] {rule['summary']}")


def run_turn(case_id, number, turn, db, catalog, store, model, client, step):
    """One case turn through handle_message; questions are answered like run_tests.py does, proposals approved."""
    def send(text, files):
        return handle_message({"text": text, "files": attachments(files)}, database_path=db, catalog=catalog,
                              model=model, client=client, step=step)

    result, asked = send(turn["say"], turn["files"]), []
    expects_proposal = "proposal" in turn["expect"]
    while expects_proposal and result.reply["type"] in ("question", "data_gap") and len(asked) < MAX_QUESTIONS_PER_TURN:
        needed = (result.reply["type"] in turn["expect"] and turn.get("if_question")
                  and contains_words(result.reply["text"], turn["mention"]))
        answer = turn["if_question"] if needed else DEFAULT_ANSWER
        asked.append({"reply": result.reply, "answer": answer, "needed": bool(needed)})
        result = send(answer, [])
    reply, interpretation = result.reply, result.interpretation
    record = {"case": case_id, "turn": number, "say": turn["say"], "expect": turn["expect"], "reply": reply["type"],
              "text": reply["text"], "asked": asked, "asked_without_need": any(not a["needed"] for a in asked),
              "model": getattr(interpretation, "model", None),
              "seconds": round(interpretation.elapsed_seconds, 1) if interpretation else None,
              "usage": getattr(interpretation, "usage", None), "draft": result.draft,
              "resolver": resolver_view(result.resolution) if result.resolution else None}
    if result.resolution is None:
        record["detail"] = f"{getattr(result.issue, 'code', 'error')}: {getattr(result.issue, 'message', result.issue)}"
    elif result.resolution.problems:
        record["detail"] = [f"{p.code}: {p.message}" for p in result.resolution.problems]

    with step("approve", {"approve": reply["type"] == "proposal"}) as span:
        if reply["type"] == "proposal":
            store.approve()
            record.update(summaries=[r.summary for r in store.list_active()],
                          removed=[r.rule_id for r in result.resolution.removes])
        record["rules"] = all_rules(db)
        span.update(output={"reply": record["reply"], "rules": record["rules"]})

    want = turn.get("after_approval")
    if reply["type"] == "proposal" and want is not None:
        got = [r.resolved_rule.checks for r in kept_rules(store.list_active(), Resolution(), catalog)[0]]
        theirs = [r["checks"] for r in want["rules"]]
        record["exact"] = same_exact(got, theirs)
        record["equivalent"] = effective([c for g in got for c in g]) == effective([c for t in theirs for c in t])
    else:
        named = contains_words(reply["text"], turn["mention"])
        record["exact"] = record["equivalent"] = reply["type"] in turn["expect"] and not expects_proposal and named
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", nargs="+", default=LEVEL_1_2)
    parser.add_argument("--model", default=None, help="default: OPENAI_MODEL from the environment / .env")
    parser.add_argument("--no-langfuse", action="store_true")
    parser.add_argument("--save", action="store_true", help="write details to scripts/eval_results/<run>.json")
    parser.add_argument("--keep-db", metavar="DIR", help="keep each case's database as DIR/<case>.sqlite")
    parser.add_argument("--show", action="store_true", help="print the resolver output and the stored rules per turn")
    args = parser.parse_args()
    load_local_environment()

    langfuse = client = None
    if not args.no_langfuse:
        from langfuse import get_client, propagate_attributes
        from langfuse.openai import OpenAI
        langfuse, client = get_client(), OpenAI(timeout=60.0, max_retries=1)
    run_id = time.strftime("eval-%Y%m%d-%H%M%S")
    catalog, results = Catalog.load(str(KIT / "data" / "db.sqlite")), []
    keep = Path(args.keep_db).resolve() if args.keep_db else None
    if keep:
        keep.mkdir(parents=True, exist_ok=True)

    class _Quiet:
        def update(self, **_):
            pass

    def step(name, data):
        if langfuse is None:
            return nullcontext(_Quiet())
        return langfuse.start_as_current_observation(as_type="span", name=name, input=data)
    print(f"run {run_id}  model {args.model or '(OPENAI_MODEL)'}")

    for case_id in args.cases:
        case = json.loads((KIT / "examples" / "cases" / f"{case_id}.json").read_text(encoding="utf-8"))
        folder = Path(tempfile.mkdtemp())
        db = folder / "db.sqlite"
        shutil.copyfile(KIT / "data" / "db.sqlite", db)
        store = RuleStore(str(db))
        for number, turn in enumerate(case["turns"], start=1):
            if langfuse is None:
                record = run_turn(case_id, number, turn, db, catalog, store, args.model, None, step)
            else:
                with langfuse.start_as_current_observation(as_type="span", name=f"{case_id} T{number}",
                                                           input={"say": turn["say"], "files": turn["files"]}) as span:
                    with propagate_attributes(session_id=f"{run_id}:{case_id}", trace_name=f"{case_id} T{number}",
                                              tags=["eval", case_id, f"level-{case['level']}"],
                                              metadata={"run": run_id}):
                        record = run_turn(case_id, number, turn, db, catalog, store, args.model, client, step)
                        span.update(output={k: record.get(k) for k in
                                            ("reply", "detail", "summaries", "removed", "exact", "equivalent")})
                        span.score_trace(name="checks_match", value=1.0 if record["equivalent"] else 0.0,
                                         comment="exact" if record["exact"] else str(record.get("detail") or ""))
            results.append(record)
            mark = "EXACT" if record["exact"] else "EQUIVALENT" if record["equivalent"] else "NO MATCH"
            asked = f"  asked {len(record['asked'])}x" + (" (not needed)" if record["asked_without_need"] else "")
            print(f"{case_id} T{number}  {mark:10s}  reply={record['reply']:8s} expect={turn['expect']}  "
                  f"{record['seconds']}s{asked if record['asked'] else ''}  {record.get('detail') or ''}", flush=True)
            if args.show and record.get("resolver"):
                show(record["resolver"], record["rules"])
        if keep:
            shutil.copyfile(db, keep / f"{case_id}.sqlite")
        shutil.rmtree(folder, ignore_errors=True)

    if langfuse is not None:
        langfuse.flush()
    exact, equivalent = sum(r["exact"] for r in results), sum(r["equivalent"] for r in results)
    print(f"\n{exact}/{len(results)} exact, {equivalent}/{len(results)} equivalent  (run {run_id})")
    if keep:
        print(f"databases: {keep}")
    if args.save:
        out = ROOT / "scripts" / "eval_results" / f"{run_id}.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"details: {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
