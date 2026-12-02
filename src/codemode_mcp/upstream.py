import itertools
import json
import subprocess
import threading
import urllib.request
from concurrent.futures import Future

from .config import argv, environment
from .shaper import compact

VERSION = "2025-06-18"


def result(message):
    if "error" in message:
        raise RuntimeError(message["error"].get("message", "upstream RPC failed"))
    return message["result"]


class Http:
    def __init__(self, spec):
        self.spec = spec
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **spec.get("headers", {}),
        }

    def send(self, msg):
        req = urllib.request.Request(
            self.spec["url"], compact(msg).encode(), self.headers.copy()
        )
        with urllib.request.urlopen(req, timeout=self.spec.get("timeout_s", 60)) as res:
            if sid := res.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = sid
            if "id" not in msg:
                return
            if res.headers.get_content_type() == "text/event-stream":
                parts = []
                for line in res:
                    line = line.decode().rstrip("\r\n")
                    if line.startswith("data:"):
                        parts.append(line[5:].lstrip(" "))
                    if not line and parts:
                        event = json.loads("\n".join(parts))
                        parts.clear()
                        if event.get("id") == msg["id"]:
                            return result(event)
                raise EOFError("SSE ended before matching response")
            response = json.load(res)
            if response.get("id") != msg["id"]:
                raise ValueError("unexpected response id")
            return result(response)

    def close(self):
        pass


class Stdio:
    def __init__(self, spec):
        self.proc = subprocess.Popen(
            argv(spec) + spec.get("args", []),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=spec.get("cwd"),
            env=environment(spec),
        )
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.pending = {}
        self.failure = None
        self.timeout = spec.get("timeout_s", 60)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        error = EOFError("stdio upstream closed")
        try:
            for line in self.proc.stdout:
                msg = json.loads(line)
                if "method" in msg:
                    if "id" in msg:
                        answer = (
                            {"result": {}}
                            if msg["method"] == "ping"
                            else {
                                "error": {"code": -32601, "message": "Method not found"}
                            }
                        )
                        self.write({"jsonrpc": "2.0", "id": msg["id"], **answer})
                    continue
                with self.lock:
                    if future := self.pending.pop(msg.get("id"), None):
                        future.set_result(msg)
        except Exception as exc:
            error = exc
        finally:
            with self.lock:
                self.failure = error
                for future in self.pending.values():
                    future.set_exception(error)
                self.pending.clear()

    def write(self, msg):
        with self.write_lock:
            self.proc.stdin.write((compact(msg) + "\n").encode())
            self.proc.stdin.flush()

    def send(self, msg):
        key = msg.get("id")
        try:
            with self.lock:
                if self.failure:
                    raise self.failure
                if key is not None:
                    self.pending[key] = future = Future()
            self.write(msg)
            if key is not None:
                return result(future.result(self.timeout))
        finally:
            with self.lock:
                self.pending.pop(key, None)

    def close(self):
        self.proc.kill()
        self.proc.wait()
        self.reader.join()
        self.proc.stdin.close()
        self.proc.stdout.close()


class Peer:
    def __init__(self, spec):
        self.spec = spec
        self.ids = itertools.count(1)
        self.guard = threading.Lock()
        limit = spec.get("max_concurrency", 4)
        if type(limit) is not int or limit < 1:
            raise ValueError("max_concurrency must be a positive integer")
        self.limit = threading.BoundedSemaphore(limit)
        self.transport = None
        self.tools = None

    def request(self, method, params, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            msg["id"] = next(self.ids)
        return self.transport.send(msg)

    def ready(self):
        with self.guard:
            if self.tools is not None:
                return
            self.transport = Http(self.spec) if "url" in self.spec else Stdio(self.spec)
            try:
                init = self.request(
                    "initialize",
                    {
                        "protocolVersion": VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "codemode-mcp", "version": "1.1"},
                    },
                )
                if isinstance(self.transport, Http):
                    self.transport.headers["MCP-Protocol-Version"] = init[
                        "protocolVersion"
                    ]
                self.request("notifications/initialized", {}, True)
                catalog, params, seen = {}, {}, set()
                while True:
                    page = self.request("tools/list", params)
                    catalog.update((t["name"], t["inputSchema"]) for t in page["tools"])
                    cursor = page.get("nextCursor")
                    if not cursor:
                        break
                    if cursor in seen:
                        raise ValueError("repeated tools/list cursor")
                    seen.add(cursor)
                    params = {"cursor": cursor}
                self.tools = catalog
            except BaseException:
                self.transport.close()
                self.transport = None
                raise

    def call(self, tool, args, raw=False, cancel=None):
        self.ready()
        while not self.limit.acquire(timeout=0.05):
            if cancel is not None and cancel.is_set():
                raise TimeoutError("caller ended")
        try:
            if cancel is not None and cancel.is_set():
                raise TimeoutError("caller ended")
            reply = self.request("tools/call", {"name": tool, "arguments": args or {}})
        finally:
            self.limit.release()
        content = reply.get("content", [])
        if reply.get("isError"):
            raise RuntimeError(" ".join(c.get("text", "") for c in content))
        if not raw and len(content) == 1 and content[0].get("type") == "text":
            text = content[0]["text"]
            try:
                return json.loads(text)
            except ValueError:
                return text
        return reply


class Pool:
    def __init__(self, cfg):
        self.peers = {name: Peer(spec) for name, spec in cfg.get("mcp", {}).items()}

    def call(self, alias, tool, args=None, raw=False, cancel=None):
        return self.peers[alias].call(tool, args, raw, cancel)

    def close(self):
        for peer in self.peers.values():
            if peer.transport:
                peer.transport.close()
