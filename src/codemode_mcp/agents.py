import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from .config import argv, environment
from .executor import capture
from .shaper import SECRET, Store, atomic, compact


FLAGS = {
    "codex": {
        "model": "-m",
        "sandbox": "-s",
        "profile": "-p",
        "output_schema": "--output-schema",
        "ephemeral": "--ephemeral",
        "skip_git_repo_check": "--skip-git-repo-check",
        "config": "-c",
        "images": "-i",
        "cwd": "-C",
    },
    "pi": dict(
        model="--model",
        provider="--provider",
        thinking="--thinking",
        tools="-t",
        exclude_tools="-xt",
        no_tools="-nt",
        no_builtin_tools="-nbt",
        session="--session",
        session_id="--session-id",
        no_session="--no-session",
        no_extensions="-ne",
        no_skills="-ns",
        no_mcp="--no-mcp",
        no_context_files="-nc",
        offline="--offline",
        mode="--mode",
        append_system_prompt="--append-system-prompt",
    ),
    "opencode": dict(
        model="-m",
        agent="--agent",
        session="-s",
        continue_last="-c",
        fork="--fork",
        worktree="-w",
        files="-f",
        title="--title",
        thinking="--thinking",
        auto="--auto",
        server="--server",
        standalone="--standalone",
        archived="--archived",
        format="--format",
    ),
}
BASE = {"codex": ["codex", "exec"], "pi": ["pi", "-p"], "opencode": ["opencode", "run"]}


def flags(mapping, options):
    result = []
    for key, value in options.items():
        flag = mapping[key]
        if isinstance(value, bool):
            if value:
                result.append(flag)
        elif value is not None:
            for v in value if isinstance(value, (tuple, list)) else [value]:
                result.extend([flag, str(v)])
    return result


def command(name, spec, prompt, final, cwd, opts):
    opts = opts.copy()
    extra = opts.pop("extra_args", [])
    base = argv(spec) if "command" in spec else BASE[name].copy()
    base += spec.get("default_flags", [])
    templated_prompt = any("{prompt}" in arg for arg in base)
    fields = {"cwd": cwd, "final": str(final), "prompt": prompt}
    base = [
        re.sub(r"\{(cwd|final|prompt)\}", lambda m: fields[m[1]], arg) for arg in base
    ]
    extraction = "stdout"
    if name == "codex":
        base += ["-o", str(final), "--color", "never"]
        opts["cwd"] = cwd
        for key, setting in [
            ("effort", "model_reasoning_effort"),
            ("service_tier", "service_tier"),
        ]:
            if key in opts:
                base += ["-c", f"{setting}={json.dumps(opts.pop(key))}"]
        extraction = "file"
    if name == "pi":
        base += ["--no-themes", "--no-prompt-templates"]
        extraction = "json_text" if opts.get("mode") == "json" else "stdout"
        for key in ("tools", "exclude_tools"):
            if isinstance(opts.get(key), (list, tuple)):
                opts[key] = ",".join(opts[key])
    if name == "opencode":
        opts = {"archived": True, "format": "json", **opts}
        extraction = "json_text" if opts["format"] == "json" else "stdout"
    base += flags({**FLAGS.get(name, {}), **spec.get("flags", {})}, opts) + extra
    if not templated_prompt:
        base.append(prompt)
    return base, spec.get("extract", extraction)


def event(line, regex=None):
    match = re.search(regex or r"\*\*(.+?)\*\*", line)
    milestone = (match.group(1) if match.lastindex else match[0]) if match else ""
    try:
        e = json.loads(line)
    except ValueError:
        return milestone, None
    if not isinstance(e, dict):
        return milestone, None
    typ = e.get("type", "")
    part = e.get("part") if isinstance(e.get("part"), dict) else {}
    if typ in ("", "text") and isinstance(text := part.get("text", e.get("text")), str):
        return milestone, text
    message = e.get("message")
    if (
        typ == "message_end"
        and isinstance(message, dict)
        and message.get("role") == "assistant"
    ):
        if isinstance(message.get("content"), str):
            return milestone, message["content"]
        return milestone, "".join(
            p.get("text", "")
            for p in message.get("content", [])
            if isinstance(p, dict) and p.get("type") == "text"
        )
    item = e.get("item")
    tool = (
        part.get("tool")
        or e.get("toolName")
        or (item.get("type") if isinstance(item, dict) else None)
    )
    return (milestone or str(tool or "")), None


def supervise(job, request, detached):
    with (job / ".active").open("a") as active:
        fcntl.flock(active, fcntl.LOCK_EX)
        _run_job(job, request, detached)


def _run_job(job, request, detached):
    cmd, mode, regex, env, cwd, cap = request
    meta = {
        "state": "running",
        "start": time.time(),
        "pid": os.getpid(),
        "detached": detached,
        "milestone": "",
    }

    def update():
        atomic(job / "meta.json", compact(meta))

    update()
    final = job / "final.txt"
    meta_lock = threading.Lock()

    def record(line):
        milestone, text = event(line, regex)
        if milestone:
            with meta_lock:
                if milestone != meta["milestone"]:
                    meta["milestone"] = SECRET.sub("[REDACTED]", milestone)[:140]
                    update()
        return text

    try:
        with (job / "events.log").open("ab", buffering=0) as log:
            proc = subprocess.Popen(
                cmd,
                env=env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            def drain_err():
                with proc.stderr:
                    for data in iter(lambda: proc.stderr.readline(cap + 1), b""):
                        log.write(data)
                        record(data.decode(errors="replace"))

            thread = threading.Thread(target=drain_err)
            thread.start()
            last_message = None
            oversized = False
            with (
                proc.stdout,
                final.open("ab") if mode != "file" else open(os.devnull, "wb") as out,
            ):
                for data in iter(lambda: proc.stdout.readline(cap + 1), b""):
                    log.write(data)
                    if mode == "json_text" and len(data) > cap:
                        oversized = True
                    line = data.decode(errors="replace")
                    text = record(line)
                    if mode == "stdout":
                        out.write(data)
                    elif mode == "json_text" and text is not None:
                        entry = json.loads(line)
                        message = (entry.get("part") or {}).get("messageID")
                        if entry.get("type") == "message_end" or (
                            message and message != last_message
                        ):
                            out.seek(0)
                            out.truncate()
                        last_message = message
                        out.write((text + "\n").encode())
            thread.join()
            rc = proc.wait()
        if oversized:
            raise ValueError("runner JSON event exceeds capture limit; see events.log")
        if rc == 0 and mode == "json_text" and final.stat().st_size == 0:
            raise ValueError("no assistant text in runner event stream; see events.log")
        if rc == 0 and not final.exists():
            raise RuntimeError("runner did not create final output")
        meta.update(rc=rc, state="done" if rc == 0 else "failed")
    except Exception as exc:
        meta.update(state="failed", milestone=f"{type(exc).__name__}: {exc}")
    meta["end"] = time.time()
    update()


class Agents:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg["jobs_dir"])
        self.store = Store(cfg)

    def _launch(self, name, prompt, cwd, options, detached):
        spec = self.cfg.get("agents", {}).get(name, {})
        cwd = str(Path(cwd or ".").resolve())
        job = self.root / ("job_" + uuid.uuid4().hex[:16])
        job.mkdir(mode=0o700, parents=True)
        cmd, mode = command(name, spec, prompt, job / "final.txt", cwd, options)
        request = [
            cmd,
            mode,
            spec.get("milestone_regex"),
            environment(spec),
            cwd,
            self.store.cap,
        ]
        if detached:
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            proc = subprocess.Popen(
                [sys.executable, "-m", "codemode_mcp.agents", str(job)],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            proc.stdin.write(compact(request).encode())
            proc.stdin.close()
            threading.Thread(target=proc.wait, daemon=True).start()
            while not (job / "meta.json").exists():
                if proc.poll() is not None:
                    raise RuntimeError("runner supervisor failed to start")
                time.sleep(0.01)
        else:
            supervise(job, request, False)
        return job.name

    def start(self, runner, prompt, cwd=None, **options):
        return self._launch(runner, prompt, cwd, options, True)

    def run(self, runner, prompt, cwd=None, max_chars=4000, **options):
        key = self._launch(runner, prompt, cwd, options, False)
        return self.read(key, max_chars)

    def _job(self, key):
        if not re.fullmatch(r"job_[a-f0-9]{16}", key):
            raise ValueError("invalid job id")
        return self.root / key

    def status(self, job_id=None):
        if job_id is None:
            return [
                self.status(p.parent.name)
                for p in sorted(self.root.glob("job_*/meta.json"))
            ]
        job = self._job(job_id)
        meta = json.loads((job / "meta.json").read_text())
        if meta["state"] == "running":
            with (job / ".active").open("rb") as active:
                try:
                    fcntl.flock(active, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    meta = json.loads((job / "meta.json").read_text())
                    if meta["state"] == "running":
                        meta.update(
                            state="failed", milestone="runner supervisor exited"
                        )
        final = job / "final.txt"
        return {
            "id": job_id,
            "state": meta["state"],
            "elapsed_s": int(meta.get("end", time.time()) - meta["start"]),
            "milestone": meta["milestone"],
            "bytes": final.stat().st_size if final.exists() else 0,
        }

    def wait(self, job_id, timeout_s=300):
        deadline = time.monotonic() + timeout_s
        while (status := self.status(job_id))["state"] == "running":
            if time.monotonic() >= deadline:
                raise TimeoutError(job_id)
            time.sleep(0.05)
        return status

    def tail(self, job_id, n=15):
        with (self._job(job_id) / "events.log").open("rb") as f:
            pos = f.seek(0, os.SEEK_END)
            chunks, lines, remaining = deque(), 0, self.store.cap
            while pos and lines <= n and remaining:
                size = min(pos, 8192, remaining)
                pos -= size
                remaining -= size
                f.seek(pos)
                data = f.read(size)
                chunks.appendleft(data)
                lines += data.count(b"\n")
        rows = b"".join(chunks).splitlines(keepends=True)
        return self.store.shape(
            b"".join(rows[-n:] if n > 0 else []).decode(errors="replace"), 4000
        )

    def read(self, job_id, max_chars=4000):
        state = self.status(job_id)["state"]
        if state == "failed":
            raise RuntimeError(
                self.status(job_id)["milestone"] + " " + self.tail(job_id, 5)
            )
        with (self._job(job_id) / "final.txt").open("rb") as f:
            raw = f.read(self.store.cap + 1)
        return self.store.shape(raw.decode(errors="replace").rstrip("\n"), max_chars)

    def stop(self, job_id):
        job = self._job(job_id)
        meta = json.loads((job / "meta.json").read_text())
        if meta["state"] == "running":
            if not meta["detached"]:
                raise ValueError("only asynchronous jobs can be stopped")
            with (job / ".active").open("a") as active:
                try:
                    fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.killpg(meta["pid"], signal.SIGKILL)
            meta.update(state="stopped", end=time.time())
            atomic(job / "meta.json", compact(meta))
        return self.status(job_id)


ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
CHROME = re.compile(r"[─│┌┐└┘╭╮╰╯]")
FOOTER = re.compile(r"^(?:[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]|[?] for shortcuts|esc to interrupt)", re.I)


class Herdr:
    def __init__(self, cfg):
        self.spec = cfg.get("cli", {}).get("herdr", {"command": ["herdr"]})
        self.store = Store(cfg)

    def _capture(self, *args):
        rc, out, err, cut, _ = capture(
            argv(self.spec) + ["agent", *map(str, args)],
            cap=self.store.cap,
            timeout=None,
            env=environment(self.spec),
        )
        if rc:
            raise RuntimeError(err or out or f"exit {rc}")
        return out.rstrip("\n"), cut

    def _call(self, *args):
        out, cut = self._capture(*args)
        if cut:
            raise ValueError("terminal command exceeded capture limit")
        return out

    def list(self, status=None, agent=None, raw=False):
        value = json.loads(self._call("list"))
        if raw:
            return value
        rows = value["result"]["agents"]
        names = dict(
            name="name",
            pane="pane_id",
            agent="agent",
            status="agent_status",
            cwd="cwd",
            title="terminal_title_stripped",
        )
        return [
            {k: r.get(v) for k, v in names.items()}
            for r in rows
            if (not status or r.get("agent_status") == status)
            and (not agent or r.get("agent") == agent)
        ]

    def read(
        self,
        target,
        lines=80,
        source="recent-unwrapped",
        delta=True,
        clean=True,
        max_chars=4000,
    ):
        raw, cut = self._capture("read", target, "--source", source, "--lines", lines)
        rows = raw.splitlines()
        if clean:
            rows = [CHROME.sub("", ANSI.sub("", s)).strip() for s in rows]
            rows = [s for s in rows if s and not FOOTER.match(s)]
        if delta:
            path = self.store.dir / "pane_cursors.json"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (path.parent / "cursor.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                cursors = json.loads(path.read_text()) if path.exists() else {}
                hashes = [hashlib.sha256(s.encode()).hexdigest()[:16] for s in rows]
                prev = cursors.get(target, [])
                overlap = min(len(prev), len(rows))
                while overlap and prev[-overlap:] != hashes[:overlap]:
                    overlap -= 1
                cursors[target] = hashes
                atomic(path, compact(cursors))
                rows = rows[overlap:]
        text = "\n".join(rows)
        if (len(text) > max_chars or cut) and text:
            return self.store.shape(raw, max_chars, truncated=cut, preview_text=text)
        return self.store.shape(text or "[unchanged]", max_chars)

    def _action(
        self, action, target, args, until, timeout_ms, auto_read, read_lines, clean
    ):
        args += flags(
            {"until": "--until", "timeout": "--timeout"},
            dict(until=until, timeout=timeout_ms),
        )
        result = self._call(action, target, *args)
        return self.read(target, lines=read_lines, clean=clean) if auto_read else result

    def prompt(
        self,
        target,
        text,
        wait=False,
        until=None,
        timeout_ms=None,
        auto_read=True,
        read_lines=80,
        clean=True,
    ):
        return self._action(
            "prompt",
            target,
            [text] + (["--wait"] if wait else []),
            until,
            timeout_ms,
            wait and auto_read,
            read_lines,
            clean,
        )

    def wait(
        self,
        target,
        until=None,
        timeout_ms=None,
        auto_read=True,
        read_lines=80,
        clean=True,
    ):
        return self._action(
            "wait", target, [], until, timeout_ms, auto_read, read_lines, clean
        )

    def send_keys(self, target, *keys):
        return self._call("send-keys", target, *keys)


if __name__ == "__main__":
    os.umask(0o077)
    supervise(Path(sys.argv[1]), json.load(sys.stdin), True)
