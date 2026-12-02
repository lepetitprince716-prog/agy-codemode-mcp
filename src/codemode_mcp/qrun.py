import argparse
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codemode_mcp.config import load
from codemode_mcp.executor import capture
from codemode_mcp.shaper import Store


def main(args=None, cfg=None):
    parser = argparse.ArgumentParser(prog="cm-qrun")
    parser.add_argument("--max-chars", type=int, default=4000)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--cwd")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    ns = parser.parse_args(args)
    cmd = ns.command[1:] if ns.command[:1] == ["--"] else ns.command
    if not cmd:
        parser.error("expected -- command [args ...]")
    store = Store(cfg or load())
    try:
        rc, out, err, cut, expired = capture(
            cmd, cap=store.cap, group=True, cwd=ns.cwd, timeout=ns.timeout
        )
    except OSError as exc:
        print(store.shape(str(exc), ns.max_chars, type(exc).__name__), file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126
    error = "TimeoutError" if expired else "ProcessError" if rc else None
    print(
        store.shape(out + err, ns.max_chars, error, cut),
        end="",
        file=sys.stderr if rc else sys.stdout,
    )
    return 124 if expired else 128 - rc if rc < 0 else rc


if __name__ == "__main__":
    sys.exit(main())
