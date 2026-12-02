import fcntl
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


SECRET = re.compile(
    r"""(?i)(?:authorization:\s*)?bearer[ \t]+[^\s"',;\\<>}]+|/mcp/[a-f0-9]{64}|"""
    r"(?:sk-|AIza|gh[po]_|xox[baprs]-)[\w.-]+"
)


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data.encode())
    os.replace(f.name, path)


def outline(value, depth=0):
    if depth >= 3 and isinstance(value, (dict, list)):
        return f"<{type(value).__name__}:{len(value)}>"
    if isinstance(value, dict):
        items = list(value.items())
        result = {k: outline(v, depth + 1) for k, v in items[:12]}
        if len(items) > 12:
            result["…"] = len(items) - 12
        return result
    if isinstance(value, list):
        return [outline(v, depth + 1) for v in value[:2]] + (
            [f"… {len(value) - 2} more"] if len(value) > 2 else []
        )
    return value[:80] + "…" if isinstance(value, str) and len(value) > 80 else value


class Store:
    def __init__(self, cfg):
        self.dir = Path(cfg["spill_dir"])
        self.cap = cfg.get("max_capture_bytes", 4 << 20)
        self.quota = cfg.get("spill_max_bytes", 64 << 20)
        self.redact = cfg.get("redact_secrets", True)

    @contextmanager
    def locked(self):
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.dir / ".lru.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def save(self, data, suffix):
        key = "sp_" + uuid.uuid4().hex[:16]
        path = self.dir / (key + suffix)
        with self.locked():
            atomic(path, data)
            files = sorted(self.dir.glob("sp_*.*"), key=lambda p: p.stat().st_mtime_ns)
            total = sum(p.stat().st_size for p in files)
            for p in files:
                if total <= self.quota:
                    break
                if p != path:
                    total -= p.stat().st_size
                    p.unlink()
        return key

    def path(self, key):
        if not re.fullmatch(r"sp_[0-9a-f]{16}", key):
            raise ValueError("invalid spill id")
        with self.locked():
            for suffix in (".json", ".txt"):
                path = self.dir / (key + suffix)
                if path.exists():
                    os.utime(path)
                    return path
        raise FileNotFoundError(key)

    def get(self, key, start=1, end=120):
        return "\n".join(
            self.path(key).read_text().splitlines()[max(0, start - 1) : end]
        )

    def grep(self, key, pattern, max_matches=40):
        rx = re.compile(pattern)
        return [s for s in self.path(key).read_text().splitlines() if rx.search(s)][
            :max_matches
        ]

    def json(self, key):
        return json.loads(self.path(key).read_text())

    def info(self, key):
        p = self.path(key)
        return {"id": key, "bytes": p.stat().st_size, "format": p.suffix[1:]}

    def shape(self, data, max_chars, error=None, truncated=False, preview_text=None):
        if max_chars < 1:
            raise ValueError("max_chars must be positive")
        raw = data.encode()
        truncated |= len(raw) > self.cap
        data = raw[: self.cap].decode(errors="ignore")
        if self.redact:
            data = SECRET.sub("[REDACTED]", data)
            if preview_text is not None:
                preview_text = SECRET.sub("[REDACTED]", preview_text)
            if error:
                error = SECRET.sub("[REDACTED]", error)
        if not error and not truncated and len(data) <= max_chars:
            short = data if preview_text is None else preview_text
            return (short or "[ok empty]")[:max_chars]
        try:
            obj = json.loads(data)
            preview = compact(outline(obj))
            suffix = ".json"
        except (ValueError, RecursionError):
            preview, suffix = None, ".txt"
        key = self.save(data, suffix)
        tag = (
            f"err type={error}" if error else f"truncated raw={len(data)}->{max_chars}"
        )
        header = (
            f"[{tag} spill={key}"
            + (" capture_truncated=true" if truncated else "")
            + "]\n"
        )
        n = max(0, max_chars - len(header))
        if preview_text is not None:
            data = preview_text
            preview = None
        if preview is not None and len(preview) > n:
            if isinstance(obj, dict):
                sketch = {}
                for k, v in obj.items():
                    sketch[k] = f"<{type(v).__name__}>"
                    if len(compact(sketch)) > n:
                        del sketch[k]
                        break
                preview = compact(sketch)
            elif isinstance(obj, list):
                summary = compact([f"… {len(obj)} items"])
                preview = summary if len(summary) <= n else "[]"
            elif isinstance(obj, str):
                preview = compact(obj[: max(0, n // 6 - 2)])
            else:
                preview = "null"
            if len(preview) > n:
                preview = ""
        if preview is None:
            if len(data) <= n:
                preview = data
            else:
                signals = "\n".join(
                    s
                    for s in data.splitlines()
                    if re.search(r"error|fail|warn|exception", s, re.I)
                )
                budget = max(0, n - 4)
                head, signal = int(budget * 0.35), int(budget * 0.10)
                tail = budget - head - signal
                preview = (
                    data[:head]
                    + "\n…\n"
                    + (data[-tail:] if tail else "")
                    + "\n"
                    + signals[:signal]
                )
        if not error:
            size = min(max_chars, len(header) + len(preview))
            header = header.replace(f"->{max_chars} ", f"->{size} ")
            actual = min(max_chars, len(header) + len(preview))
            header = header.replace(f"->{size} ", f"->{actual} ")
        return (header + preview)[:max_chars]
