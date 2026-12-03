import ast
import collections
import json
import math
import os
import re
import socket
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from .agents import Agents, Herdr
from .config import argv, environment
from .executor import capture
from .shaper import Store, compact


class Files:
    def read(self, path, start=1, end=None, max_chars=None):
        with Path(path).open() as f:
            return "".join(islice(f, max(0, start - 1), end))[:max_chars]

    def head(self, path, n=40):
        return self.read(path, end=n)

    def tail(self, path, n=40):
        with Path(path).open() as f:
            return "".join(collections.deque(f, maxlen=n))

    def grep(self, pattern, path=".", glob=None, max_matches=50):
        path, rx, found = Path(path), re.compile(pattern), []
        for p in [path] if path.is_file() else sorted(path.rglob(glob or "*")):
            if p.is_file():
                with p.open(errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if rx.search(line):
                            if len(found) >= max_matches:
                                return found
                            found.append(f"{p}:{i}:{line.rstrip()}")
        return found

    def glob(self, pattern, path=".", limit=200):
        return sorted(map(str, Path(path).glob(pattern)))[:limit]

    def json(self, path):
        return json.loads(Path(path).read_text())

    def jsonl(self, path, limit=None, where=None):
        with Path(path).open() as f:
            rows = (json.loads(s) for s in f if s.strip())
            if where:
                rows = (
                    r
                    for r in rows
                    if (where(r) if callable(where) else where.items() <= r.items())
                )
            return list(islice(rows, limit))

    def stat(self, path):
        s = Path(path).stat()
        return {"bytes": s.st_size, "mtime": s.st_mtime, "mode": s.st_mode}


@dataclass
class ShResult:
    rc: int
    out: str
    err: str
    truncated: bool

    @property
    def ok(self):
        return self.rc == 0

    def lines(self):
        return self.out.splitlines()

    def head(self, n=40):
        return self.lines()[:n]

    def tail(self, n=40):
        return self.lines()[-n:] if n else []

    def grep(self, pat):
        return [s for s in self.lines() if re.search(pat, s)]

    def json(self):
        return json.loads(self.out)


def shell(
    cmd,
    cwd=None,
    timeout=30,
    shell=True,
    check=False,
    *,
    cap=4 << 20,
    env=None,
    stdin=None,
):
    rc, out, err, cut, expired = capture(
        cmd, cwd=cwd, timeout=timeout, shell=shell, cap=cap, env=env, data=stdin
    )
    if expired:
        raise TimeoutError(f"command exceeded {timeout}s")
    if check and rc:
        raise RuntimeError(f"exit {rc}: {err or out}")
    return ShResult(rc, out, err, cut)


def batch(fns, max_workers=8, return_exceptions=True):
    def invoke(fn):
        try:
            return fn()
        except Exception as exc:
            if not return_exceptions:
                raise
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(invoke, fns))


class Mcp:
    def __init__(self, path, aliases=None):
        self.path = path
        self._aliases = None if aliases is None else tuple(sorted(aliases))

    def __dir__(self):
        return sorted({*super().__dir__(), *(self._aliases or ())})

    def call(self, alias, tool, args=None, raw=False):
        return self._rpc("call", dict(alias=alias, tool=tool, args=args, raw=raw))

    def _rpc(self, method, params):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(self.path)
            conn.sendall(
                (
                    compact(dict(jsonrpc="2.0", id=1, method=method, params=params))
                    + "\n"
                ).encode()
            )
            with conn.makefile("rb") as f:
                reply = json.loads(f.readline())
        if "error" in reply:
            raise RuntimeError(reply["error"]["message"])
        return reply["result"]

    def __getattr__(self, alias):
        if (alias.startswith("__") and alias.endswith("__")) or (
            self._aliases is not None and alias not in self._aliases
        ):
            raise AttributeError(alias)

        class Tools:
            def __getattr__(_, tool):
                if tool.startswith("__") and tool.endswith("__"):
                    raise AttributeError(tool)
                return lambda **args: self.call(alias, tool, args)

        return Tools()


def bindings(cfg, path, mcp_aliases=None):
    sh = partial(shell, cap=cfg["max_capture_bytes"])

    def cli(spec, *args, parse=None, stdin=None, cwd=None, timeout=None):
        res = sh(
            argv(spec) + list(map(str, args)),
            cwd=cwd,
            timeout=timeout or spec.get("timeout", 30),
            shell=False,
            check=True,
            env=environment(spec),
            stdin=stdin,
        )
        mode = parse or spec.get("parse", "text")
        if mode == "json":
            return res.json()
        if mode == "lines":
            return res.lines()
        return res.out

    def emit(obj):
        print(compact(obj))

    return dict(
        json=json,
        re=re,
        os=os,
        math=math,
        collections=collections,
        statistics=statistics,
        Path=Path,
        fs=Files(),
        sh=sh,
        batch=batch,
        mcp=Mcp(path, mcp_aliases),
        agents=Agents(cfg),
        herdr=Herdr(cfg),
        spill=Store(cfg),
        emit=emit,
        cli=SimpleNamespace(
            **{name: partial(cli, spec) for name, spec in cfg.get("cli", {}).items()}
        ),
    )


class Output:
    def __init__(self, stream):
        self.stream = stream
        self.written = False

    def write(self, text):
        self.written |= bool(text)
        return self.stream.write(text)

    def __getattr__(self, key):
        return getattr(self.stream, key)


def main():
    cfg, code, path, *rest = json.load(sys.stdin)
    scope = {"__name__": "__main__", **bindings(cfg, path, rest[0] if rest else None)}
    tree = ast.parse(code, "<cm_exec>")
    tail = (
        tree.body.pop().value
        if tree.body and isinstance(tree.body[-1], ast.Expr)
        else None
    )
    sys.stdout = Output(sys.stdout)
    exec(compile(tree, "<cm_exec>", "exec"), scope)
    if tail is not None:
        value = eval(compile(ast.Expression(tail), "<cm_exec>", "eval"), scope)
        if not sys.stdout.written and value is not None:
            try:
                text = value if isinstance(value, str) else compact(value)
            except TypeError:
                text = str(value)
            raw = (text + "\n").encode()
            cap = cfg["max_capture_bytes"]
            Mcp(path)._rpc(
                "display", [raw[:cap].decode(errors="ignore"), len(raw) > cap]
            )


if __name__ == "__main__":
    main()
