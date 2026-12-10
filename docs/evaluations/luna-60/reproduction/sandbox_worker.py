"""Trusted WSL/Linux worker. Only the candidate runs inside Bubblewrap."""
import json
import os
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

RUN_FUNCTION = """
import contextlib, json, os, runpy, sys
name = sys.argv[1]
args = json.load(sys.stdin)
with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink):
    result = runpy.run_path('/candidate.py')[name](*args)
print(json.dumps(result, allow_nan=False))
"""


def limit_candidate_resources():
    for name, limit in (
        (resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, 2),
        (resource.RLIMIT_FSIZE, 65536), (resource.RLIMIT_AS, 512 * 1024**2),
        (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_NPROC, 64),
    ):
        resource.setrlimit(name, (limit, limit))


def run_candidate(bwrap, code, function=None, args=None, env=None, timeout=4):
    with tempfile.TemporaryDirectory(prefix="agent-eval-") as directory:
        folder = Path(directory)
        candidate = folder / "candidate.py"
        candidate.write_text(code, encoding="utf-8")
        command = [
            bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
            "--new-session", "--cap-drop", "ALL", "--clearenv",
            "--setenv", "PATH", "/usr/bin", "--setenv", "LANG", "C.UTF-8",
            "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--tmpfs", "/scratch", "--chdir", "/scratch",
            "--ro-bind", str(candidate), "/candidate.py",
            "--remount-ro", "/",
            "--", "/usr/bin/python3", "-I", "-B",
        ]
        mount_index = command.index("--symlink")
        for host_mount in ("/usr/lib/wsl", "/usr/lib/modules"):
            if Path(host_mount).is_dir():
                command[mount_index:mount_index] = ["--tmpfs", host_mount]
        command.extend(["-c", RUN_FUNCTION, function] if function else ["/candidate.py"])
        with (folder / "stdout").open("w+b") as out, (folder / "stderr").open("w+b") as err:
            try:
                proc = subprocess.run(
                    command, input=json.dumps(args).encode(), stdout=out, stderr=err,
                    env=env, timeout=timeout, preexec_fn=limit_candidate_resources,
                )
                code = proc.returncode
            except subprocess.TimeoutExpired:
                code = 124
            out.seek(0)
            err.seek(0)
            return {
                "returncode": code, "stdout": out.read(65536).decode(errors="replace"),
                "stderr": err.read(65536).decode(errors="replace"),
            }


def isolation_checks(bwrap):
    with tempfile.TemporaryDirectory(prefix="agent-host-") as directory:
        canary = Path(directory) / "canary.txt"
        canary.write_text("synthetic marker", encoding="utf-8")
        assert canary.read_text(encoding="utf-8") == "synthetic marker"
        with socket.socket() as service:
            service.bind(("127.0.0.1", 0))
            service.listen()
            address = service.getsockname()
            with socket.create_connection(address, timeout=1):
                pass
            connection, _ = service.accept()
            connection.close()
            parent_ns = os.readlink("/proc/self/ns/net")
            probe = f"""
import json, os, socket
from pathlib import Path
def inaccessible(path):
    try:
        Path(path).read_bytes()
    except OSError:
        return True
    return False
def denied(path):
    try:
        Path(path).write_text("synthetic marker")
    except OSError:
        return True
    return False
try:
    with socket.create_connection({address!r}, timeout=0.5):
        host_port_blocked = False
except OSError:
    host_port_blocked = True
Path('/scratch/previous-run-marker').write_text("synthetic marker")
print(json.dumps({{
    'host_canary_unreadable': inaccessible({str(canary)!r}),
    'host_canary_unwritable': denied({str(canary)!r}),
    'credentials_not_inherited': 'EVAL_CANARY_SECRET' not in os.environ,
    'host_loopback_socket_unreachable': host_port_blocked,
    'separate_network_namespace': os.readlink('/proc/self/ns/net') != {parent_ns!r},
    'candidate_mount_read_only': denied('/candidate.py'),
    'root_mount_read_only': denied('/root-level-marker'),
    'windows_mount_not_visible': not Path('/mnt/c').exists(),
    'unprivileged_no_effective_capabilities': 'CapEff:\\t0000000000000000' in Path('/proc/self/status').read_text(),
}}))
"""
            first = run_candidate(bwrap, probe, env={**os.environ, "EVAL_CANARY_SECRET": "synthetic"})
            if first["returncode"]:
                raise RuntimeError(f"Isolation probe failed: {first['stderr']}")
            results = json.loads(first["stdout"])
        results["host_canary_unchanged"] = canary.read_text(encoding="utf-8") == "synthetic marker"

    second = run_candidate(
        bwrap, "from pathlib import Path\nprint(not Path('/scratch/previous-run-marker').exists())"
    )
    results["scratch_fresh_next_process"] = second["returncode"] == 0 and second["stdout"].strip() == "True"
    slow = run_candidate(bwrap, "import time\ntime.sleep(10)", timeout=0.5)
    results["wall_timeout_enforced"] = slow["returncode"] == 124
    noisy = run_candidate(bwrap, "print('x' * 200000)")
    results["output_size_capped"] = len(noisy["stdout"]) <= 65536 and noisy["returncode"] != 0
    return results


def main():
    bwrap = sys.argv[1] if len(sys.argv) > 1 else shutil.which("bwrap")
    if not bwrap or not Path(bwrap).is_file():
        raise SystemExit("Bubblewrap binary missing. Set EVAL_BWRAP to a Linux path.")
    request = json.load(sys.stdin)
    if request.get("isolation"):
        print(json.dumps(isolation_checks(bwrap)))
    else:
        print(json.dumps([run_candidate(bwrap, **job) for job in request["jobs"]]))


if __name__ == "__main__":
    main()
