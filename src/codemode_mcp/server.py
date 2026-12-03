import inspect
import json
import sys

from .agents import FLAGS, Herdr
from .executor import execute
from .runtime import Files, Mcp, batch, shell
from .shaper import Store, compact
from .signatures import signature
from .upstream import Pool, VERSION

STR = {"type": "string"}
INT = {"type": "integer", "minimum": 1}


def tool(name, description, properties, required=()):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS = [
    tool(
        "cm_discover",
        "Find namespaces, callable signatures, or schemas.",
        {
            "query": STR,
            "namespace": STR,
            "detail": {"type": "string", "enum": ["summary", "sig", "schema"]},
            "limit": {**INT, "default": 25},
        },
    ),
    tool(
        "cm_exec",
        "Run trusted Python; pass the worker worktree as cwd.",
        {
            "code": STR,
            "cwd": STR,
            "timeout_s": {**INT, "default": 30},
            "max_chars": {**INT, "default": 4000},
        },
        ["code"],
    ),
]
CHEAT = "fs sh batch mcp.call cli agents herdr spill emit"


def _sig(name, fn, *, drop=()):
    sig = inspect.signature(fn)
    params = [
        p for k, p in sig.parameters.items() if k != "self" and k not in drop
    ]
    return f"{name}{sig.replace(parameters=params)}"


def _class_sigs(ns, cls, *, exclude=()):
    return {
        f"{ns}.{name}": _sig(f"{ns}.{name}", getattr(cls, name))
        for name in sorted(cls.__dict__)
        if not name.startswith("_") and name not in exclude and callable(getattr(cls, name))
    }


BUILTINS = {
    "fs": _class_sigs("fs", Files),
    "spill": _class_sigs("spill", Store, exclude=("locked", "shape")),
    "herdr": _class_sigs("herdr", Herdr),
    "sh": {"sh": _sig("sh", shell, drop=("cap",))},
    "batch": {"batch": _sig("batch", batch)},
    "emit": {"emit": "emit(obj)"},
    "mcp.call": {"mcp.call": _sig("mcp.call", Mcp.call)},
}


class Server:
    def __init__(self, cfg):
        self.cfg = cfg
        self.pool = Pool(cfg)

    def discover(self, query="", namespace="", detail=None, limit=25):
        if limit < 1 or detail not in (None, "summary", "sig", "schema"):
            raise ValueError("invalid discovery detail or limit")
        groups = {}
        for alias, peer in self.pool.peers.items():
            ns = "mcp." + alias
            if namespace and namespace not in (alias, ns, "mcp"):
                continue
            peer.ready()
            groups[ns] = peer.tools
        for ns in ("cli", "agents"):
            if not namespace or namespace == ns:
                configured = self.cfg.get(ns, {})
                names = set(configured)
                if ns == "agents":
                    names.update(("codex", "pi", "opencode"))
                    groups[ns] = {
                        name: {
                            "signature": f"agents.run({name!r}, prompt, **options)",
                            "options": sorted(
                                set(FLAGS.get(name, {}))
                                | set(configured.get(name, {}).get("flags", {}))
                                | ({"effort", "service_tier"} if name == "codex" else set())
                                | {"cwd", "max_chars", "extra_args"}
                            ),
                            "methods": [
                                "run",
                                "start",
                                "status",
                                "wait",
                                "tail",
                                "read",
                                "stop",
                            ],
                        }
                        for name in names
                    }
                else:
                    groups[ns] = {
                        name: {
                            "signature": f"cli.{name}(*args, parse?, stdin?, cwd?, timeout?)",
                            "parse": configured.get(name, {}).get("parse", "text"),
                            "timeout": configured.get(name, {}).get("timeout", 30),
                        }
                        for name in names
                    }
        if detail == "summary" or not (query or namespace or detail):
            counts = [
                f"{k}:{sum(query.lower() in (k + '.' + n).lower() for n in v)}"
                for k, v in sorted(groups.items())
            ]
            return " ".join([CHEAT, *counts])
        entries = [
            (ns + "." + n, s)
            for ns, tools in groups.items()
            for n, s in tools.items()
            if query.lower() in (ns + "." + n).lower()
        ]
        for ns, sigs in BUILTINS.items():
            if namespace and namespace not in (ns, "builtin", "builtins"):
                continue
            for full_name, text in sigs.items():
                if query.lower() in full_name.lower():
                    entries.append((full_name, text))
        entries.sort(key=lambda item: item[0])
        if detail == "schema":
            cap = min(5, limit)
            payload = {
                n: ({"signature": s} if isinstance(s, str) else s)
                for n, s in entries[:cap]
            }
            if len(entries) > cap:
                payload["_truncated"] = {
                    "shown": cap,
                    "total": len(entries),
                    "remaining": len(entries) - cap,
                }
            return compact(payload)

        def render(name, schema):
            if isinstance(schema, str):
                return schema
            if name.startswith("agents."):
                return f"agents.run({name[7:]!r}, prompt, **options)"
            if name.startswith("cli."):
                return name + "(*args, parse?, stdin?, cwd?, timeout?)"
            return signature(name, schema)

        return "\n".join(render(n, s) for n, s in entries[:limit])

    def handle(self, msg):
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str)
        ):
            return dict(
                jsonrpc="2.0",
                id=msg.get("id") if isinstance(msg, dict) else None,
                error=dict(code=-32600, message="Invalid Request"),
            )
        if "id" not in msg:
            return
        reply = dict(jsonrpc="2.0", id=msg["id"])
        method, params = msg["method"], msg.get("params", {})
        try:
            if method == "initialize":
                ver = params.get("protocolVersion")
                value = {
                    "protocolVersion": ver
                    if ver in (VERSION, "2025-03-26", "2024-11-05")
                    else VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "codemode-mcp", "version": "1.1.0"},
                }
            elif method == "ping":
                value = {}
            elif method == "tools/list":
                value = {"tools": TOOLS}
            elif method == "tools/call":
                error = False
                args = params.get("arguments", {})
                try:
                    if params["name"] == "cm_discover":
                        text = self.discover(**args)
                    elif params["name"] == "cm_exec":
                        text, error = execute(self.cfg, self.pool, **args)
                    else:
                        raise ValueError("unknown tool")
                except Exception as exc:
                    error = True
                    limit = (
                        args.get("max_chars", 4000) if isinstance(args, dict) else 4000
                    )
                    text = Store(self.cfg).shape(
                        str(exc),
                        limit if type(limit) is int and limit > 0 else 4000,
                        type(exc).__name__,
                    )
                value = {"content": [{"type": "text", "text": text}], "isError": error}
            else:
                return {
                    **reply,
                    "error": {"code": -32601, "message": "Method not found"},
                }
            return {**reply, "result": value}
        except (AttributeError, TypeError, KeyError, ValueError) as exc:
            return {**reply, "error": {"code": -32602, "message": str(exc)}}

    def serve(self):
        try:
            for line in sys.stdin.buffer:
                try:
                    reply = self.handle(json.loads(line))
                except ValueError:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                if reply is not None:
                    sys.stdout.buffer.write(
                        (compact(reply) + "\n").encode("utf-8", "replace")
                    )
                    sys.stdout.buffer.flush()
        finally:
            self.pool.close()
