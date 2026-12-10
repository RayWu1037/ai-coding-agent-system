"""Validate frozen fixtures and run two independent, signed-in Codex passes."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile
import time

from runner_components import MODEL, SCHEMA, digest, grade, run_cli, sandbox

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "benchmark_manifest.json"
PRIVATE = ROOT / "grader/hidden_fixtures.json"
SEEDS = {1: 20261210, 2: 20261211}


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_inputs():
    tasks = json.loads(MANIFEST.read_text(encoding="utf-8"))["tasks"]
    fixtures = json.loads(PRIVATE.read_text(encoding="utf-8"))
    ids = {t["id"] for t in tasks}
    if len(tasks) != 60 or len(ids) != 60 or ids != set(fixtures):
        raise RuntimeError("The manifest and grader must cover the same 60 unique tasks.")
    for task in tasks:
        definition = fixtures[task["id"]]
        cases = definition["cases"]
        if len(cases) != 5:
            raise RuntimeError(f"Expected five hidden cases for {task['id']}.")
        args = {json.dumps(item[0], sort_keys=True) for item in (task["example"], *cases)}
        if len(args) != 6:
            raise RuntimeError(f"Repeated public or hidden inputs for {task['id']}.")
    return tasks, fixtures


def hashes():
    return {"manifest_sha256": digest(MANIFEST), "private_fixtures_sha256": digest(PRIVATE)}


def validate(tasks, fixtures):
    checks = sandbox({"isolation": True})
    if not checks or not all(checks.values()):
        raise RuntimeError("Isolation check failed.")

    def check_task(task):
        fixture = fixtures[task["id"]]
        cases = fixture["cases"]
        bad = grade(task, task["broken"], cases)
        good = grade(task, fixture["control"], [task["example"], *cases])
        return {
            "id": task["id"], "category": task["category"], "difficulty": task["difficulty"],
            "original": bad, "reference": good,
            "verified": "pass" in good and good == ["pass"] * 6 and bad != ["pass"] * 5,
        }

    with ThreadPoolExecutor(max_workers=3) as pool:
        by_task = list(pool.map(check_task, tasks))
    valid = sum(t["verified"] for t in by_task)
    write_json(ROOT / "fixture_verification.json",
               {**hashes(), "isolation": checks, "validated": valid, "tasks": by_task})
    print(f"{valid}/{len(tasks)} fixtures validated and {len(checks)} isolation probes passed", flush=True)
    if valid != len(tasks):
        raise RuntimeError("At least one fixture failed; inspect fixture_verification.json.")


def existing_chatgpt_environment():
    denied = {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
              "OPENAI_BASE_URL", "OPENAI_API_BASE", "CODEX_API_BASE"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in denied}
    env["PYTHONUTF8"] = "1"
    auth = subprocess.run(["cmd.exe", "/d", "/c", "codex.cmd", "login", "status"],
                          env=env, text=True, capture_output=True, timeout=15)
    if auth.returncode or "Logged in using ChatGPT" not in auth.stdout + auth.stderr:
        raise RuntimeError("Existing ChatGPT sign-in required; no request made.")
    return env


def failure_reason(outcome):
    if outcome["tool_items"]:
        return "unexpected_tool_activity"
    if outcome["stop"] == "timeout":
        return "codex_timeout"
    if outcome["stop"] != "completed" or outcome["exit_code"]:
        diagnostic = (outcome.get("error_tail", "") + " " + outcome.get("turn_error", "")).casefold()
        if any(s in diagnostic for s in ("rate limit", "usage limit", "quota", "credit_balance")):
            return "rate_or_quota_limit"
        return "codex_incomplete"
    if outcome["grade_error"]:
        return "grader_error"
    if outcome["public"] is None:
        return "invalid_candidate"
    if outcome["public"] != "pass":
        return "public_" + outcome["public"]
    for reason in ("timeout", "runtime_error", "invalid_output", "wrong_answer"):
        if reason in outcome["hidden"]:
            return "hidden_" + reason
    return None


def run_task(task, fixture, env, folder):
    with tempfile.TemporaryDirectory(prefix="codex-repair-pilot-") as cwd:
        response_schema = Path(cwd) / "response_schema.json"
        write_json(response_schema, SCHEMA)
        result = run_cli(task, cwd, response_schema, env)
    code = result.pop("candidate")
    start = time.monotonic()
    public, hidden, error_name = None, [], None
    if code and result["stop"] == "completed" and result["exit_code"] == 0 and not result["tool_items"]:
        (folder / f"{task['id']}_candidate.txt").write_text(code + "\n", encoding="utf-8")
        try:
            public, *hidden = grade(task, code, [task["example"], *fixture["cases"]])
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            error_name = type(exc).__name__
    result.update(task_id=task["id"], difficulty=task["difficulty"], category=task["category"],
                  event="result", model=MODEL, public=public, hidden=hidden, grade_error=error_name,
                  grader_seconds=round(time.monotonic() - start, 3))
    result["reason"] = failure_reason(result)
    result["passed"] = result["reason"] is None and public == "pass" and hidden == ["pass"] * 5
    return result


def run_round(tasks, fixtures, number):
    seal = json.loads((ROOT / "fixture_verification.json").read_text(encoding="utf-8"))
    if seal["validated"] != 60 or any(seal[key] != value for key, value in hashes().items()):
        raise RuntimeError("Expected the verified, unchanged 60-task benchmark.")
    current_isolation = sandbox({"isolation": True})
    if not current_isolation or not all(current_isolation.values()):
        raise RuntimeError("Isolation check failed; no request made.")
    env = existing_chatgpt_environment()
    folder = ROOT / f"round_{number}"
    folder.mkdir(exist_ok=True)
    journal = folder / "trials.jsonl"
    previous = ([json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
                if journal.exists() else [])
    started = {item["task_id"] for item in previous if item["event"] == "dispatch"}
    if len(started) != sum(item["event"] == "dispatch" for item in previous):
        raise RuntimeError("Duplicate dispatch in prior journal.")
    completed = {item["task_id"] for item in previous if item["event"] == "result"}
    if completed != started:
        raise RuntimeError("An earlier dispatch has uncertain status. Investigate before proceeding.")
    deck = list(tasks)
    random.Random(SEEDS[number]).shuffle(deck)
    queue = [t for t in deck if t["id"] not in started]
    with journal.open("a", encoding="utf-8") as log:
        for index, task in enumerate(queue, start=len(started) + 1):
            log.write(json.dumps({"task_id": task["id"], "event": "dispatch", "model": MODEL, "index": index}) + "\n")
            log.flush()
            result = run_task(task, fixtures[task["id"]], env, folder)
            log.write(json.dumps(result, ensure_ascii=False) + "\n")
            log.flush()
            print(f"Round {number} {index}/60 {task['id']} "
                  f"{'pass' if result['passed'] else result['reason']} {result['model_seconds']:.3f}s", flush=True)
            if result["reason"] in {"unexpected_tool_activity", "rate_or_quota_limit", "grader_error"}:
                raise RuntimeError("Stopped after recording " + result["reason"])


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-only", action="store_true")
    mode.add_argument("--approved-round", type=int, choices=(1, 2))
    args = parser.parse_args()
    if not PRIVATE.is_file():
        parser.error("The frozen private grader/hidden_fixtures.json is required.")
    tasks, fixtures = read_inputs()
    if args.verify_only:
        validate(tasks, fixtures)
    else:
        folder = ROOT / f"round_{args.approved_round}"
        folder.mkdir(exist_ok=True)
        lock = folder / "runner.lock"
        with lock.open("x", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        try:
            run_round(tasks, fixtures, args.approved_round)
        finally:
            lock.unlink()


if __name__ == "__main__":
    main()
