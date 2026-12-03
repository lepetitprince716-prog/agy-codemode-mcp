import fcntl
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import fields, is_dataclass
from pathlib import Path


def _json_default(obj):
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: getattr(obj, f.name) for f in fields(obj)}
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=lambda x: (type(x).__name__, str(x)))
    if isinstance(obj, bytes):
        return obj.decode(errors="replace")
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def compact(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=_json_default
    )


SECRET = re.compile(
    r"""(?<![A-Za-z0-9_])(?:(?i:authorization:\s*bearer)[ \t]+[^\s"',;\\<>}]+|"""
    r"""(?i:bearer)[ \t]+(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{12,}|"""
    r"""(?i:bearer)[ \t]+[A-Za-z0-9._~+/=-]{20,}|"""
    r"(?:ctx7)?sk-(?:proj-|live-|test-|ant-|or-v1-)?[A-Za-z0-9_-]{20,}|"
    r"AIza[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{16,})|"
    r"(?i:\\?/mcp\\?/[a-f0-9]{64})"
)
JSON_BEARER = re.compile(
    r"""(?i)("authorization"\s*:\s*")bearer[ \t]+[^\s"',;\\<>}]+"""
)


def redact_text(text):
    return SECRET.sub("[REDACTED]", JSON_BEARER.sub(r"\1[REDACTED]", text))


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data.encode("utf-8", "replace"))
    os.replace(f.name, path)


OUTLINE_TIERS = (
    (1500, 500, 8, 24),
    (400, 200, 4, 16),
    (0, 80, 2, 12),
)


def outline(value, depth=0, *, str_limit=80, list_limit=2, dict_limit=12):
    if depth >= 3 and isinstance(value, (dict, list)):
        return f"<{type(value).__name__}:{len(value)}>"
    if isinstance(value, dict):
        items = list(value.items())
        result = {
            k: outline(
                v,
                depth + 1,
                str_limit=str_limit,
                list_limit=list_limit,
                dict_limit=dict_limit,
            )
            for k, v in items[:dict_limit]
        }
        if len(items) > dict_limit:
            result["…"] = len(items) - dict_limit
        return result
    if isinstance(value, list):
        return [
            outline(
                v,
                depth + 1,
                str_limit=str_limit,
                list_limit=list_limit,
                dict_limit=dict_limit,
            )
            for v in value[:list_limit]
        ] + ([f"… {len(value) - list_limit} more"] if len(value) > list_limit else [])
    return (
        value[:str_limit] + "…"
        if isinstance(value, str) and len(value) > str_limit
        else value
    )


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
        if self.redact:
            data = redact_text(data)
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
        raw = data.encode("utf-8", "replace")
        truncated |= len(raw) > self.cap
        data = raw[: self.cap].decode(errors="ignore")
        if self.redact:
            data = redact_text(data)
            if preview_text is not None:
                preview_text = redact_text(preview_text)
            if error:
                error = redact_text(error)
        if not error and not truncated and len(data) <= max_chars:
            short = data if preview_text is None else preview_text
            return (short or "[ok empty]")[:max_chars]
        try:
            obj = json.loads(data)
            suffix = ".json"
        except (ValueError, RecursionError):
            obj, suffix = None, ".txt"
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
        preview = None
        if preview_text is not None:
            data = preview_text
        elif suffix == ".json":
            for min_budget, str_limit, list_limit, dict_limit in OUTLINE_TIERS:
                if n < min_budget:
                    continue
                candidate = compact(
                    outline(
                        obj,
                        str_limit=str_limit,
                        list_limit=list_limit,
                        dict_limit=dict_limit,
                    )
                )
                if self.redact:
                    candidate = redact_text(candidate)
                preview = candidate
                if len(candidate) <= n:
                    break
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
