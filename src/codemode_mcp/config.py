import json
import os
import re
import tomllib
from pathlib import Path


def expand(value):
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ[m[1]], value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


def load(path=None):
    path = path or os.environ.get("CODEMODE_CONFIG")
    cfg = {}
    if path:
        file = Path(path).expanduser()
        cfg = expand(
            (json.loads if file.suffix == ".json" else tomllib.loads)(file.read_text())
        )
    for spec in cfg.get("mcp", {}).values():
        if ref := spec.get("url_from_mcp_config"):
            filename, alias = ref.rsplit("#", 1)
            server = expand(
                json.loads(Path(filename).expanduser().read_text())["mcpServers"][alias]
            )
            spec["url"] = server.get("url") or server["serverUrl"]
            spec["headers"] = {**server.get("headers", {}), **spec.get("headers", {})}
    base = Path.home() / ".cache/codemode-mcp"
    for key, default in (("spill_dir", base / "spills"), ("jobs_dir", base / "jobs")):
        cfg[key] = str(Path(cfg.get(key, default)).expanduser().resolve())
    cfg.setdefault("max_capture_bytes", 4 << 20)
    if type(cfg["max_capture_bytes"]) is not int or cfg["max_capture_bytes"] < 1:
        raise ValueError("max_capture_bytes must be a positive integer")
    return cfg


def environment(spec):
    env = {**os.environ, **spec.get("env", {})}
    for key in spec.get("unset_env", []):
        env.pop(key, None)
    return env


def argv(spec):
    cmd = spec["command"]
    return [os.path.expanduser(s) for s in ([cmd] if isinstance(cmd, str) else cmd)]
