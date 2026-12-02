import argparse
import sys

from . import qrun
from .config import load
from .executor import execute
from .server import Server


def main(args=None):
    parser = argparse.ArgumentParser(prog="codemode-mcp")
    parser.add_argument("--config")
    parser.add_argument(
        "action",
        nargs="?",
        choices=["serve", "discover", "exec", "qrun"],
        default="serve",
    )
    parser.add_argument("rest", nargs=argparse.REMAINDER)
    opts = parser.parse_args(args)
    cfg = load(opts.config)
    if opts.action == "qrun":
        return qrun.main(opts.rest, cfg)
    server = Server(cfg)
    if opts.action == "serve":
        if opts.rest:
            parser.error("unexpected arguments")
        server.serve()
        return 0
    sub = argparse.ArgumentParser(prog=f"codemode-mcp {opts.action}")
    try:
        if opts.action == "discover":
            sub.add_argument("query", nargs="?", default="")
            sub.add_argument("--namespace", default="")
            sub.add_argument("--detail", choices=["schema", "summary", "sig"])
            sub.add_argument("--limit", type=int, default=25)
            print(server.discover(**vars(sub.parse_args(opts.rest))))
            return 0
        sub.add_argument("code", nargs="?")
        sub.add_argument("--cwd")
        sub.add_argument("--timeout-s", type=int, default=30)
        sub.add_argument("--max-chars", type=int, default=4000)
        ns = sub.parse_args(opts.rest)
        if ns.code is None:
            ns.code = sys.stdin.read()
        text, error = execute(cfg, server.pool, **vars(ns))
        print(text, end="" if text.endswith("\n") else "\n")
        return int(error)
    finally:
        server.pool.close()


if __name__ == "__main__":
    sys.exit(main())
