---
name: codemode
description: Use a trusted local Code Mode MCP server for discovery, bounded inspection, and parallel calls.
---

Start with `cm_discover({})` for namespace counts. Filter by namespace or query before asking for schemas. In AGY and other MCP hosts the only model-visible tools are `cm_discover` and `cm_exec` from this server. Do joins, filtering, and counting inside Python; return the answer with `emit`.

```python
rows = batch([lambda k=k: mcp.catalog.lookup(key=k) for k in keys])
emit([r for r in rows if isinstance(r, dict) and r.get("ok") is False])
```

- A Swarm worker MUST pass its assigned worktree as `cm_exec.cwd` on every call. A child starts fresh each time. Relative paths, shell commands, CLI adapters, and runner processes resolve against that directory.
- Poll incrementally with the host's native `swarm_wait(since=last_cursor)` when available. Save the returned cursor between calls; keep polling state in the worker, not in the coordinator's checkout.
- Respect the board's **byte** cap. Encode the final serialized post to UTF-8 and check its length; trim at a character boundary before posting. Prefer a short result and reference over a full log.
- Fan out independent operations with `batch`. Read results in input order and handle error records. Never resubmit a mutating tool after a timeout without checking what happened.
- Use `agents.start` for intentional background jobs. Save its ID; inspect `agents.status(id)`, then `agents.read(id)` after completion. Use `tail` for diagnosis, not repeated polling. For an interactive pane use `herdr.prompt(..., wait=True)` or `herdr.wait(...)`; a delta read returns only new lines.
- A spill ID names retained, redacted output. Use `spill.grep` or a small line range before re-reading a whole object. A capture-limit marker means bytes were discarded before persistence.
- Approve `cm_exec` as a shell-equivalent tool. Host hooks such as `PreToolUse` see the outer request; they do not approve every file, subprocess, or forwarded call separately. Use the client's sandbox and permissions deliberately. Never feed untrusted output back to `exec`.
