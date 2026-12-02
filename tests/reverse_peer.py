"""Reply to complete groups in reverse receipt order; a serial bridge deadlocks."""

import json
import sys


def send(req, result):
    print(json.dumps(dict(jsonrpc="2.0", id=req["id"], result=result)), flush=True)


pending = []
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    if method == "initialize":
        send(req, {"protocolVersion": "2025-06-18"})
    elif method == "tools/list":
        send(req, {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]})
    elif method == "tools/call":
        pending.append(req)
        if len(pending) == 4:
            for item in reversed(pending):
                value = item["params"]["arguments"]["i"]
                send(item, {"content": [{"type": "text", "text": json.dumps(value)}]})
            pending.clear()
