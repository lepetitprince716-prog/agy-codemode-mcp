"""Offline comparison; --token-counter PROGRAM optionally supplies an exact host tokenizer."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from codemode_mcp.config import load  # noqa: E402
from codemode_mcp.server import Server  # noqa: E402
from codemode_mcp.shaper import compact  # noqa: E402

N = 8
EXPECTED = [
    {"shard": k, "sum": sum(80 * k + i for i in range(0, 80, 13))} for k in range(N)
]
QUESTION = "Report the sum of FAIL values for each of the eight shards in order."
SHELL = {
    "name": "run_command",
    "description": "Run a shell command in the working directory.",
    "inputSchema": {
        "type": "object",
        "required": ["command"],
        "properties": {"command": {"type": "string"}},
    },
}


class Meter:
    def __init__(self, counter):
        self.parts = Counter()
        self.counter = counter
        self.add("question", QUESTION)
        self.start = time.perf_counter()

    def add(self, part, value):
        s = value if isinstance(value, str) else compact(value)
        if self.counter:
            n = int(subprocess.check_output([self.counter], input=s, text=True))
        else:
            n = len(re.findall(r"\w+|\s+|[^\w\s]", s))
        self.parts[part] += n

    def report(self, answer):
        if answer != EXPECTED:
            raise AssertionError((answer, EXPECTED))
        self.add("final", answer)
        return dict(
            correct=True,
            tokens=sum(self.parts.values()),
            parts=dict(self.parts),
            elapsed_s=round(time.perf_counter() - self.start, 4),
        )


def native(parallel, counter):
    m = Meter(counter)
    m.add("schemas", [SHELL])
    cmds = [f"python3 fixture.py {k}" for k in range(N)]
    if parallel:
        cmds = [cmd + " | awk '$2 == \"FAIL\" {s += $1} END {print s}'" for cmd in cmds]

    def run(cmd):
        return subprocess.check_output(
            cmd, shell=True, text=True, cwd=ROOT / "benchmarks"
        )

    with ThreadPoolExecutor(max_workers=N if parallel else 1) as pool:
        outputs = list(pool.map(run, cmds))
    answer = []
    for k, (cmd, output) in enumerate(zip(cmds, outputs)):
        m.add("calls", dict(name="run_command", arguments={"command": cmd}))
        m.add(
            "responses",
            {"content": [{"type": "text", "text": output}], "isError": False},
        )
        amount = (
            int(output)
            if parallel
            else sum(
                int(s.split()[0]) for s in output.splitlines() if s.split()[1] == "FAIL"
            )
        )
        answer.append({"shard": k, "sum": amount})
    return m.report(answer)


def coded(config, parallel, counter):
    m = Meter(counter)
    p = subprocess.Popen(
        [sys.executable, "-m", "codemode_mcp", "--config", str(config)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=ROOT / "benchmarks",
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
    )

    def rpc(method, params):
        p.stdin.write(
            compact({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            + "\n"
        )
        p.stdin.flush()
        return json.loads(p.stdout.readline())["result"]

    def call(part, name, **args):
        params = {"name": name, "arguments": args}
        m.add(part + "_input", params)
        response = rpc("tools/call", params)
        m.add(part + "_output", response)
        text = response["content"][0]["text"]
        if response["isError"]:
            raise RuntimeError(text)
        return text

    try:
        rpc("initialize", {"protocolVersion": "2025-06-18"})
        m.add("schemas", rpc("tools/list", {})["tools"])
        call("discover", "cm_discover", namespace="cli")
        code = (
            "def one(i):\n rows=cli.shard(i).splitlines()\n return {'shard':i,'sum':"
            "sum(int(r.split()[0]) for r in rows if r.split()[1]=='FAIL')}\n"
        )
        code += (
            "batch([lambda i=i:one(i) for i in range(8)])"
            if parallel
            else "[one(i) for i in range(8)]"
        )
        preview = call("exec", "cm_exec", code=code, cwd=".", max_chars=100)
        key = re.search(r"spill=(sp_\w+)", preview)[1]
        answer = json.loads(
            call("reread", "cm_exec", code=f"spill.json('{key}')", cwd=".")
        )
        return m.report(answer)
    finally:
        p.stdin.close()
        p.wait(timeout=5)
        p.stdout.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--token-counter", help="executable: text on stdin, integer count on stdout"
    )
    ap.add_argument(
        "--live-config", help="also measure discovery against configured live catalogs"
    )
    ns = ap.parse_args()
    c = ns.token_counter
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "fixture.json"
        config.write_text(
            compact(
                {
                    "spill_dir": tmp,
                    "jobs_dir": tmp,
                    "cli": {
                        "shard": {
                            "command": [
                                sys.executable,
                                str(ROOT / "benchmarks/fixture.py"),
                            ]
                        }
                    },
                }
            )
        )
        serial = coded(config, False, c)
        parallel = coded(config, True, c)
        results = dict(
            native_sequential=native(False, c),
            native_filtered_parallel=native(True, c),
            codemode_parallel=parallel,
            codemode_serial_control=serial,
            batch_speedup=round(serial["elapsed_s"] / parallel["elapsed_s"], 2),
        )
    if ns.live_config:
        live = Server(load(ns.live_config))
        try:
            start = time.perf_counter()
            summary = live.discover()
            results["live_catalog"] = dict(
                chars=len(summary), elapsed_s=round(time.perf_counter() - start, 4)
            )
        finally:
            live.pool.close()
    print(
        compact(
            {
                "tokenizer": c or "fixture lexical tokens (not provider billing)",
                **results,
            }
        )
    )


if __name__ == "__main__":
    main()
