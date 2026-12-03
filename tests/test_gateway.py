import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from codemode_mcp.config import load
from codemode_mcp.executor import execute
from codemode_mcp.server import Server
from codemode_mcp.shaper import Store, compact
from codemode_mcp.signatures import signature

SCHEMA = {
    "type": "object",
    "properties": {"raw": {"type": "boolean"}, "key": {"type": "integer"}},
    "required": ["key"],
}
CATALOG = [{"name": n, "inputSchema": SCHEMA} for n in ("dashed-tool", "lookup")]


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cfg = dict(
            spill_dir=str(self.dir / "spills"),
            jobs_dir=str(self.dir / "jobs"),
            max_capture_bytes=4 << 20,
        )

    def server(self):
        server = Server(self.cfg)
        self.addCleanup(server.pool.close)
        return server

    def wire(self, messages):
        config = self.dir / "wire.json"
        config.write_text(compact(self.cfg))
        proc = subprocess.run(
            [sys.executable, "-m", "codemode_mcp", "--config", str(config)],
            input="".join(compact(m) + "\n" for m in messages),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return [json.loads(s) for s in proc.stdout.splitlines()]

    def request(self, method, params=None, key=1):
        return dict(jsonrpc="2.0", id=key, method=method, params=params or {})


class Wire(Fixture):
    def test_referenced_signature(self):
        schema = {
            "$defs": {"Value": {"type": "array", "items": {"enum": [1, 2]}}},
            "properties": {
                "value": {"$ref": "#/$defs/Value"},
                "note": {"type": ["string", "null"]},
            },
            "required": ["value"],
        }
        self.assertEqual(
            signature("read", schema), "read(value:list[int], note?:None|str)"
        )

    def test_frozen_prefix(self):
        req = self.request("tools/list")
        before = self.wire([req])[0]["result"]
        self.cfg["mcp"] = {"offline": {"command": ["this-command-must-not-run"]}}
        after = self.wire([req])[0]["result"]
        self.assertEqual(before, after)
        self.assertEqual(
            [t["name"] for t in before["tools"]], ["cm_discover", "cm_exec"]
        )
        self.assertEqual(
            hashlib.sha256(compact(before).encode()).hexdigest(),
            "6718057a1b2fc9a1c596e63d0b39bf3958d7cec00d81a12f15347ac23f42e778",
        )

    def test_negotiation(self):
        for ver in ["2025-03-26", "2024-11-05", "2025-06-18", "unknown"]:
            (reply,) = self.wire(
                [self.request("initialize", {"protocolVersion": ver}, "abc")]
            )
            self.assertEqual(reply["id"], "abc")
            self.assertEqual(
                reply["result"]["protocolVersion"],
                ver if ver != "unknown" else "2025-06-18",
            )
            self.assertIs(
                reply["result"]["capabilities"]["tools"]["listChanged"], False
            )

    def test_stdio_tool_and_notification(self):
        def call(code):
            return self.request(
                "tools/call", {"name": "cm_exec", "arguments": {"code": code}}
            )

        good, bad = self.wire(
            [
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                call("emit({'猫': 2})"),
                call("raise ValueError('bad')"),
            ]
        )
        self.assertEqual(
            good["result"]["content"], [{"type": "text", "text": '{"猫":2}\n'}]
        )
        self.assertIs(good["result"]["isError"], False)
        self.assertIs(bad["result"]["isError"], True)
        self.assertIn("ValueError", bad["result"]["content"][0]["text"])


class Upstreams(Fixture):
    def http(self, hold=None):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(
                    (msg, dict((k.lower(), v) for k, v in self.headers.items()))
                )
                method = msg["method"]
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                sse = False
                if method == "initialize":
                    result = {"protocolVersion": "2025-03-26"}
                elif method == "tools/list":
                    if msg["params"].get("cursor") == "page2":
                        result = {"tools": CATALOG[:1]}
                    else:
                        result = {"tools": CATALOG[1:], "nextCursor": "page2"}
                        sse = True
                else:
                    if hold is not None:
                        hold.wait(4)
                    if msg["params"]["name"] == "broken":
                        self.send_error(503)
                        return
                    result = {"content": [{"type": "text", "text": "[1,2]"}]}
                    sse = True
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/event-stream" if sse else "application/json"
                )
                if method == "initialize":
                    self.send_header("Mcp-Session-Id", "session-test")
                self.end_headers()
                resp = compact({"jsonrpc": "2.0", "id": msg["id"], "result": result})
                self.wfile.write(
                    (
                        ":keepalive\n\ndata: {}\n\nevent: message\ndata: "
                        + resp
                        + "\n\n"
                        if sse
                        else resp
                    ).encode()
                )

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=http.serve_forever, daemon=True)
        t.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.cfg["mcp"] = {
            "catalog": {"url": "http://127.0.0.1:" + str(http.server_port)}
        }
        return self.server(), requests

    def test_pinned_discovery(self):
        server, _ = self.http()
        self.assertEqual(
            server.discover(),
            "fs sh batch mcp.call cli agents herdr spill emit agents:3 cli:0 mcp.catalog:2",
        )
        sig = server.discover(namespace="catalog")
        self.assertEqual(
            sig,
            "mcp.catalog.dashed-tool(key:int, raw?:bool)\nmcp.catalog.lookup(key:int, raw?:bool)",
        )
        self.assertEqual(server.discover(query="catalog", limit=1), sig.splitlines()[0])
        self.assertEqual(
            json.loads(server.discover(query="lookup", detail="schema")),
            {"mcp.catalog.lookup": SCHEMA},
        )
        self.assertEqual(server.discover(namespace="catalog"), sig)

    def test_builtin_discovery_and_upstream_cache(self):
        server, reqs = self.http()
        self.cfg["mcp"]["offline"] = {"command": ["this-command-must-not-run"]}
        isolated = self.server()
        fs_sigs = isolated.discover(namespace="fs", detail="sig")
        self.assertIn("fs.read(path, start=1, end=None, max_chars=None)", fs_sigs)
        self.assertIn(
            "spill.save(data, suffix)", isolated.discover(namespace="spill", detail="sig")
        )
        self.assertIn("sh(cmd,", isolated.discover(namespace="sh", detail="sig"))
        self.assertNotIn("cap=", isolated.discover(namespace="sh", detail="sig"))
        self.assertIn("batch(fns,", isolated.discover(namespace="batch", detail="sig"))
        self.assertEqual(isolated.discover(namespace="emit", detail="sig"), "emit(obj)")
        self.assertIn("herdr.read(", isolated.discover(namespace="herdr", detail="sig"))
        self.assertIn(
            "mcp.call(alias, tool", isolated.discover(namespace="mcp.call", detail="sig")
        )
        self.assertEqual(
            json.loads(isolated.discover(namespace="emit", detail="schema")),
            {"emit": {"signature": "emit(obj)"}},
        )
        self.assertIn("spill.grep(", server.discover(query="spill.grep"))
        first = server.discover(namespace="catalog", detail="sig")
        second = server.discover(namespace="catalog", detail="sig")
        self.assertEqual(first, second)
        self.assertEqual(sum(m["method"] == "tools/list" for m, _ in reqs), 2)

    def test_agents_cli_schema_and_truncation_notice(self):
        self.cfg["agents"] = {
            f"a{i}": {"command": ["echo"], "flags": {"custom_opt": "--custom"}, "env": {"SECRET": "topsecret"}}
            for i in range(6)
        }
        self.cfg["cli"] = {
            "box": {"command": ["/usr/bin/env"], "parse": "json", "timeout": 12, "env": {"TOKEN": "hidden"}}
        }
        server = self.server()
        agents_schema = json.loads(server.discover(namespace="agents", detail="schema"))
        self.assertEqual(
            agents_schema["_truncated"], {"shown": 5, "total": 9, "remaining": 4}
        )
        self.assertIn("custom_opt", agents_schema["agents.a0"]["options"])
        self.assertNotIn("topsecret", json.dumps(agents_schema))
        cli_schema = json.loads(server.discover(namespace="cli", detail="schema"))
        self.assertEqual(
            cli_schema,
            {
                "cli.box": {
                    "signature": "cli.box(*args, parse?, stdin?, cwd?, timeout?)",
                    "parse": "json",
                    "timeout": 12,
                }
            },
        )
        self.assertNotIn("hidden", json.dumps(cli_schema))

    def test_dir_mcp_lists_aliases_without_leaking_specs(self):
        self.cfg["mcp"] = {
            "chief": {"url": "http://127.0.0.1:9/secret", "headers": {"X-Key": "nope"}},
            "alpha": {"command": ["true"]},
        }
        server = self.server()
        out, error = execute(
            self.cfg,
            server.pool,
            "emit([sorted(k for k in dir(mcp) if not k.startswith('_')), hasattr(mcp, 'chief'), hasattr(mcp, 'nope')])",
        )
        self.assertFalse(error, out)
        names, has_chief, has_nope = json.loads(out)
        self.assertIn("chief", names)
        self.assertIn("alpha", names)
        self.assertIn("call", names)
        self.assertTrue(has_chief)
        self.assertFalse(has_nope)
        self.assertNotIn("secret", out)
        self.assertNotIn("nope", out)

    def test_http_session_pagination_no_retry(self):
        server, reqs = self.http()
        code = "emit([mcp.catalog.lookup(key=0),mcp.call('catalog','dashed-tool',{'raw':True},raw=True)])"
        text, error = execute(self.cfg, server.pool, code)
        self.assertFalse(error, text)
        self.assertEqual(
            json.loads(text), [[1, 2], {"content": [{"type": "text", "text": "[1,2]"}]}]
        )
        with self.assertRaises(Exception):
            server.pool.call("catalog", "broken")
        self.assertEqual(
            [m["method"] for m, h in reqs],
            ["initialize", "notifications/initialized", "tools/list", "tools/list"]
            + ["tools/call"] * 3,
        )
        self.assertTrue(
            all(
                h["mcp-session-id"] == "session-test"
                and h["mcp-protocol-version"] == "2025-03-26"
                for m, h in reqs[1:]
            )
        )
        self.assertEqual(reqs[-2][0]["params"]["arguments"], {"raw": True})

    def test_stdio_reverse_order_and_large_ipc(self):
        self.cfg["mcp"] = {
            "test": {
                "command": [
                    sys.executable,
                    str(Path(__file__).with_name("reverse_peer.py")),
                ]
            }
        }
        server = self.server()
        code = "emit(batch([lambda i=i:mcp.test.echo(i=i,blob='x'*90000) for i in range(12)]))"
        text, error = execute(self.cfg, server.pool, code, timeout_s=8)
        self.assertFalse(error, text)
        self.assertEqual(json.loads(text), list(range(12)))

    def test_timeout_does_not_dispatch_queued_calls(self):
        release = threading.Event()
        server, reqs = self.http(release)
        server.pool.peers["catalog"].ready()
        try:
            text, error = execute(
                self.cfg,
                server.pool,
                "batch([lambda:mcp.catalog.lookup(key=7)]*12,max_workers=12)",
                timeout_s=2,
            )
            self.assertTrue(error)
            self.assertIn("TimeoutError", text)
            self.assertEqual(sum(m["method"] == "tools/call" for m, _ in reqs), 4)
        finally:
            release.set()
        # An independent call is a barrier: the old queue cannot claim a released slot.
        server.pool.call("catalog", "lookup", {"key": 8})
        self.assertEqual(sum(m["method"] == "tools/call" for m, _ in reqs), 5)


class Execution(Fixture):
    def test_linked_worktree_identity(self):
        repo, worker = self.dir / "coordinator", self.dir / "worker"

        def git(*args):
            subprocess.run(["git", *map(str, args)], check=True, capture_output=True)

        git("init", "-q", repo)
        git(
            "-C",
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "fixture",
        )
        git("-C", repo, "worktree", "add", "--quiet", "--detach", worker, "HEAD")
        for path in (repo, worker):
            (path / "owner").write_text(path.name)
        out, error = execute(
            self.cfg,
            self.server().pool,
            "emit([fs.read('owner'),sh('git rev-parse --show-toplevel').out.strip()])",
            cwd=worker,
        )
        self.assertFalse(error, out)
        self.assertEqual(json.loads(out), ["worker", str(worker.resolve())])

    def test_binary_stdout_suppresses_display(self):
        output, error = execute(
            self.cfg, self.server().pool, "os.write(1,b'answer'); Path('other')"
        )
        self.assertFalse(error, output)
        self.assertEqual(output, "answer")

    def test_file_and_shell_helpers(self):
        (self.dir / "rows").write_text('{"n":1}\n{"n":2}\n')
        code = """r = sh("printf 'one\\ntwo\\n'")
emit([fs.head('rows',1),fs.tail('rows',1),fs.jsonl('rows',where={'n':2}),
      fs.grep('2','rows'),fs.stat('rows')['bytes'],r.ok,r.rc,r.lines(),r.tail(1),r.grep('two')])"""
        output, error = execute(self.cfg, self.server().pool, code, cwd=self.dir)
        self.assertFalse(error, output)
        self.assertEqual(
            json.loads(output),
            [
                '{"n":1}\n',
                '{"n":2}\n',
                [{"n": 2}],
                ['rows:2:{"n":2}'],
                16,
                True,
                0,
                ["one", "two"],
                ["two"],
                ["two"],
            ],
        )

    def test_worktree_and_json_errors(self):
        self.cfg["cli"] = {
            "where": {"command": [sys.executable, "-c", "import os;print(os.getcwd())"]}
        }
        (self.dir / "unique").write_text("local")
        s = self.server()
        code = "emit([fs.read('unique'),sh('pwd').out.strip(),cli.where().strip(),batch([lambda:1/0])])"
        out, error = execute(self.cfg, s.pool, code, cwd=self.dir)
        self.assertFalse(error, out)
        self.assertEqual(
            json.loads(out),
            [
                "local",
                str(self.dir.resolve()),
                str(self.dir.resolve()),
                [{"ok": False, "error": "ZeroDivisionError: division by zero"}],
            ],
        )

    def test_timeout_kills_descendant(self):
        flag = self.dir / "survived"
        child = (
            f"import time,pathlib;time.sleep(1.3);pathlib.Path({str(flag)!r}).touch()"
        )
        code = f"import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',{child!r}]);print('started');time.sleep(20)"
        out, error = execute(
            self.cfg, self.server().pool, code, timeout_s=0.6, max_chars=100
        )
        self.assertTrue(error)
        self.assertIn("TimeoutError", out)
        self.assertIn("started", out)
        time.sleep(1.4)
        self.assertFalse(flag.exists())

    def test_shared_capture_limit(self):
        self.cfg["max_capture_bytes"] = 3000
        code = "import sys\nfor i in range(200):\n print('x'*5000);print('y'*5000,file=sys.stderr)"
        out, error = execute(self.cfg, self.server().pool, code, max_chars=200)
        self.assertFalse(error, out)
        self.assertLessEqual(len(out), 200)
        self.assertIn("capture_truncated=true", out)
        self.assertLessEqual(
            next((self.dir / "spills").glob("sp_*")).stat().st_size, 3000
        )

    def test_trailing_expression(self):
        server = self.server()
        for code, expected in [
            ("v=40\nv+2", "42\n"),
            ("print('hey'); 2+2", "hey\n"),
            ("pass", "[ok empty]"),
        ]:
            self.assertEqual(execute(self.cfg, server.pool, code), (expected, False))

    def test_emit_shresult_and_path_serialization(self):
        server = self.server()
        code = "r = sh(\"printf 'ok\\n'\"); emit({'res': r, 'p': Path('demo'), 's': {'b', 'a'}})"
        out, error = execute(self.cfg, server.pool, code, cwd=self.dir)
        self.assertFalse(error, out)
        self.assertEqual(
            json.loads(out),
            {
                "res": {"rc": 0, "out": "ok\n", "err": "", "truncated": False},
                "p": "demo",
                "s": ["a", "b"],
            },
        )
        tail_out, tail_err = execute(
            self.cfg, server.pool, "sh(\"printf 'tail\\n'\")", cwd=self.dir
        )
        self.assertFalse(tail_err, tail_out)
        self.assertEqual(
            json.loads(tail_out),
            {"rc": 0, "out": "tail\n", "err": "", "truncated": False},
        )


class Shaping(Fixture):
    def test_json_bearer_redaction_retains_structure(self):
        payload = compact({"Authorization": "Bearer opaque", "next": "x" * 500})
        store = Store(self.cfg)
        output = store.shape(payload, 100)
        key = re.search(r"spill=(\w+)", output)[1]
        self.assertEqual(
            store.json(key), {"Authorization": "[REDACTED]", "next": "x" * 500}
        )
        self.assertIsInstance(json.loads(output.split("\n", 1)[1]), dict)

    def test_redaction_before_return_and_spill(self):
        store = Store(self.cfg)
        secrets = [
            "sk-" + "a" * 30,
            "AIza" + "x" * 30,
            "ghp_" + "x" * 30,
            "gho_" + "x" * 30,
            "xoxb-" + "x" * 30,
            "Authorization: Bearer " + "x" * 30,
            "/mcp/" + "a" * 64,
        ]
        raw = "\n".join(secrets)
        self.assertEqual(store.shape(raw, 1000), "\n".join(["[REDACTED]"] * 7))
        text = store.shape(raw + "\n" + "z" * 1000, 120)
        key = re.search(r"spill=(\w+)", text)[1]
        self.assertEqual(store.path(key).stat().st_mode & 0o777, 0o600)
        self.assertNotIn(secrets[0], store.get(key))
        self.assertEqual(store.get(key).count("[REDACTED]"), 7)
        self.assertLessEqual(len(text), 120)

    def test_redaction_preserves_task_and_ordinary_ids(self):
        store = Store(self.cfg)
        safe = [
            "task-12345",
            "task-eial",
            "disk-001",
            "mask-abcde12345",
            "ask-foo12345",
            "task-abcdefghijklmnopqrstuvwxyz12345",
            "flask-server-99",
            "my_sk-12345678901234567890",
            "sk-12345",
            "the bearer of bad news",
            "Bearer authentication is required",
            'WWW-Authenticate: Bearer realm="registry"',
        ]
        self.assertEqual(json.loads(store.shape(compact(safe), 2000)), safe)
        prefixed = [
            "sk-proj-" + "A" * 20,
            "sk-ant-" + "B" * 20,
            "sk-or-v1-" + "C" * 20,
            "ctx7sk-" + "d" * 20,
            "ghu_" + "D" * 20,
            "github_pat_" + "E" * 20,
            "bearer " + "e" * 20,
            "/mcp/" + "aB" * 32,
        ]
        self.assertEqual(
            json.loads(store.shape(compact(prefixed), 2000)), ["[REDACTED]"] * 8
        )
        diff_line = "-sk-proj-" + "A" * 35
        self.assertEqual(store.shape(diff_line, 200), "-[REDACTED]")
        lower_auth = store.shape(compact({"Authorization": "bearer opaque"}), 200)
        self.assertEqual(json.loads(lower_auth), {"Authorization": "[REDACTED]"})
        escaped = '{"url":"https:\\/\\/example.invalid\\/mcp\\/' + "a" * 64 + '","pad":"' + "z" * 5000 + '"}'
        shaped = store.shape(escaped, 3500)
        self.assertNotIn("a" * 64, shaped)
        saved_key = store.save("sk-proj-" + "F" * 25, ".txt")
        self.assertEqual(store.get(saved_key), "[REDACTED]")

    def test_lone_surrogate_and_defaultdict_dataclass(self):
        from collections import defaultdict
        from dataclasses import dataclass

        @dataclass
        class Box:
            counts: object

        encoded = compact(Box(defaultdict(int, {"ok": 1})))
        self.assertEqual(json.loads(encoded), {"counts": {"ok": 1}})
        req_surrogate = self.request(
            "tools/call",
            {
                "name": "cm_exec",
                "arguments": {
                    "code": 'print(json.dumps({"note": "x"*90 + chr(0xD800), "pad": "z"*5000}))',
                    "max_chars": 3500,
                },
            },
            key=1,
        )
        req_ping = self.request("ping", key=2)
        replies = self.wire([req_surrogate, req_ping])
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[1]["result"], {})

    def test_eviction_and_error_budget(self):
        store = Store({**self.cfg, "spill_max_bytes": 1})
        first = store.shape("a" * 1000, 100)
        key = re.search(r"spill=(\w+)", first)[1]
        second = store.shape("b" * 1000, 100, "Boom")
        with self.assertRaises(FileNotFoundError):
            store.path(key)
        self.assertEqual(store.get(re.search(r"spill=(\w+)", second)[1]), "b" * 1000)
        for n in (1, 20, 50, 100):
            self.assertLessEqual(len(store.shape("traceback" * 100, n, "Error")), n)

    def test_json_outline(self):
        store = Store(self.cfg)
        obj = {"rows": list(range(1000))}
        text = store.shape(compact(obj), 150)
        self.assertIn('"rows":[0,1,"… 998 more"]', text)
        self.assertEqual(store.json(re.search(r"spill=(\w+)", text)[1]), obj)

    def test_json_outline_scales_with_budget(self):
        store = Store(self.cfg)
        note = "a" * 85
        obj = {"note": note, "items": [f"item-{i}" for i in range(10)], "blob": "z" * 5000}
        text = store.shape(compact(obj), 3500)
        self.assertLessEqual(len(text), 3500)
        body = json.loads(text.split("\n", 1)[1])
        self.assertEqual(body["note"], note)
        self.assertGreater(len(body["items"]), 3)

    def test_reference_and_expansion(self):
        cfg = self.dir / "cfg.json"
        ref = self.dir / "client.json"
        ref.write_text(
            compact(
                {
                    "mcpServers": {
                        "catalog": {
                            "serverUrl": "https://example.invalid",
                            "headers": {"A": "b"},
                        }
                    }
                }
            )
        )
        cfg.write_text(
            compact(
                {
                    "mcp": {"a": {"url_from_mcp_config": str(ref) + "#catalog"}},
                    "root": "${HOME}",
                }
            )
        )
        data = load(cfg)
        self.assertEqual(data["root"], os.environ["HOME"])
        self.assertEqual(data["mcp"]["a"]["headers"], {"A": "b"})
        self.assertEqual(data["mcp"]["a"]["url"], "https://example.invalid")
