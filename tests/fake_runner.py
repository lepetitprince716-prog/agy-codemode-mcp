"""Offline native-argv and terminal fixture."""

import json
import os
import sys
import time
from pathlib import Path

kind, *args = sys.argv[1:]
root = Path(os.environ["FIXTURE_DIR"])
(root / "argv.json").write_text(
    json.dumps([kind, args, os.getcwd(), os.environ.get("STRIP_ME")])
)
if kind == "herdr":
    action = args[1]
    if action == "list":
        row = dict(
            name="demo",
            pane_id="p",
            agent="pi",
            agent_status="idle",
            cwd="/work",
            terminal_title_stripped="title",
            terminal_id="duplicated",
        )
        print(json.dumps({"result": {"agents": [row]}}))
    elif action == "read":
        print((root / "screen").read_text())
    else:
        (root / "action.json").write_text(json.dumps(args))
elif kind == "codex":
    print("**Validated input**", flush=True)
    Path(args[args.index("-o") + 1]).write_text("final answer")
elif kind == "opencode":
    print(json.dumps({"type": "tool_use", "part": {"tool": "read"}}), flush=True)
    print(json.dumps({"type": "text", "part": {"text": "final answer"}}), flush=True)
elif kind == "pi" and "--mode" in args and args[args.index("--mode") + 1] == "json":
    print(json.dumps({"type": "tool_execution_start", "toolName": "search"}))
    print(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "final answer"}],
                },
            }
        )
    )
else:
    if "--slow" in args:
        time.sleep(20)
    print("final answer")
print("stderr noise", file=sys.stderr)
