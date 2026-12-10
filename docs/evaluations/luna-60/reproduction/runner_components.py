"""Shared Codex CLI and hidden-judge code for the six-category benchmark."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

REPRODUCTION = Path(__file__).resolve().parent

MODEL = "gpt-5.6-luna"

SCHEMA = {
    "type": "object",
    "properties": {"code": {"type": "string"}},
    "required": ["code"],
    "additionalProperties": False,
}

PROHIBITED_ITEMS = {
    "command_execution", "file_change", "mcp_tool_call", "web_search",
    "collab_tool_call", "dynamic_tool_call", "image_view",
}


def linux_path(path):
    if sys.platform != "win32":
        return str(path)
    result = subprocess.run(["wsl.exe", "-d", "Ubuntu", "--", "wslpath", "-a", "-u", path.as_posix()],
                            text=True, capture_output=True, timeout=15, check=True)
    return result.stdout.strip()


def sandbox(request):
    command = ["wsl.exe", "-d", "Ubuntu", "--"] if sys.platform == "win32" else []
    command += ["/usr/bin/python3", linux_path(REPRODUCTION / "sandbox_worker.py")]
    bwrap = os.environ.get("EVAL_BWRAP")
    if bwrap:
        command.append(bwrap)
    launcher_env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    proc = subprocess.run(
        command, input=json.dumps(request).encode("ascii"), capture_output=True,
        timeout=25, check=False, env=launcher_env,
    )
    if proc.returncode:
        raise RuntimeError("Sandbox worker failed: " + proc.stderr.decode(errors="replace")[:2000])
    return json.loads(proc.stdout)


def exact_value(actual, expected):
    if type(actual) in (int, float) and type(expected) in (int, float):
        return actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(exact_value(a, b) for a, b in zip(actual, expected))
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(exact_value(actual[k], v) for k, v in expected.items())
    return actual == expected


def grade(task, code, cases):
    jobs = [{"code": code, "function": task["function"], "args": args} for args, _ in cases]
    outcomes = []
    for result, (_, expected) in zip(sandbox({"jobs": jobs}), cases, strict=True):
        status = "wrong_answer"
        if result["returncode"] == 124:
            status = "timeout"
        elif result["returncode"]:
            status = "runtime_error"
        else:
            try:
                status = "pass" if exact_value(json.loads(result["stdout"]), expected) else "wrong_answer"
            except ValueError:
                status = "invalid_output"
        outcomes.append(status)
    return outcomes


def task_prompt(task):
    args, expected = task["example"]
    return (
        f"Repair the following Python function in one standalone .py file.\n"
        f"Preserve the public function name {task['function']} and its parameters. "
        "Use only the Python standard library. Return the complete source file only.\n"
        f"Contract: {task['contract']}\nPublic example: args={args!r}, return={expected!r}.\n"
        f"Broken source:\n{task['broken']}"
    )


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_events(stdout):
    result = {"candidate": None, "usage": None, "stop": "missing_turn_completion",
              "tool_items": [], "turns_started": 0}
    final_text = None
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "turn.started":
            result["turns_started"] += 1
        elif kind in ("item.started", "item.completed"):
            item = event.get("item", {})
            if item.get("type") in PROHIBITED_ITEMS:
                result["tool_items"].append(item["type"])
            if kind == "item.completed" and item.get("type") == "agent_message":
                final_text = item.get("text")
        elif kind == "turn.completed":
            result["stop"] = "completed"
            result["usage"] = event.get("usage")
        elif kind == "turn.failed":
            result["stop"] = "failed"
            result["turn_error"] = str(event.get("error", ""))[:1600]
    if final_text:
        try:
            data = json.loads(final_text)
            if isinstance(data, dict) and isinstance(data.get("code"), str):
                result["candidate"] = data["code"].strip()
        except ValueError:
            pass
    return result


def run_cli(task, cwd, schema_path, env):
    command = [
        "cmd.exe", "/d", "/c", "codex.cmd", "-a", "never", "exec",
        "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
        "--ephemeral", "--json", "--sandbox", "read-only", "-m", MODEL,
        "--disable", "shell_tool", "--disable", "apps", "--disable", "plugins",
        "--disable", "multi_agent", "--disable", "hooks",
        "--disable", "image_generation", "--disable", "skill_search",
        "--disable", "fast_mode", "--disable", "shell_snapshot",
        "-c", "web_search=disabled", "-c", "mcp_servers={}",
        "-c", "model_reasoning_effort=low",
        "--output-schema", str(schema_path), "-",
    ]
    prompt = task_prompt(task) + "\nRespond once with the repaired source in the code field. Use no tools.\n"
    start = time.monotonic()
    try:
        process = subprocess.run(
            command, cwd=cwd, input=prompt.encode("utf-8"), capture_output=True,
            env=env, timeout=95,
        )
        result = parse_events(process.stdout.decode("utf-8", errors="replace"))
        result["exit_code"] = process.returncode
        if process.returncode:
            result["error_tail"] = process.stderr.decode("utf-8", errors="replace")[-1600:]
    except subprocess.TimeoutExpired as error:
        result = parse_events((error.stdout or b"").decode("utf-8", errors="replace"))
        result.update(stop="timeout", exit_code=124)
    result["model_seconds"] = round(time.monotonic() - start, 3)
    return result
