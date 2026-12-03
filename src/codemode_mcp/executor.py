import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .shaper import Store, compact


def capture(cmd, *, data=None, timeout=30, cap=4 << 20, group=False, **kw):
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=group,
        **kw,
    )
    streams = [bytearray(), bytearray()]
    clipped = expired = False
    remaining = cap

    def retain(buf, chunk, budget):
        if len(buf) + len(chunk) <= budget:
            buf.extend(chunk)
        else:
            head = budget * 35 // 100
            tail = budget - head
            prefix = buf[:head]
            prefix.extend(chunk[: head - len(prefix)])
            if tail:
                if len(chunk) < tail:
                    prefix.extend(buf[-(tail - len(chunk)) :])
                prefix.extend(chunk[-tail:])
            buf[:] = prefix

    deadline = None if timeout is None else time.monotonic() + timeout

    def left():
        return None if deadline is None else max(0, deadline - time.monotonic())

    with selectors.DefaultSelector() as sel:
        for index, pipe in enumerate((proc.stdout, proc.stderr)):
            sel.register(pipe, selectors.EVENT_READ, index)
        if data is not None:
            payload = memoryview(data.encode())
            sel.register(proc.stdin, selectors.EVENT_WRITE, 2)
        try:
            while sel.get_map():
                if left() == 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                for key, _ in sel.select(left()):
                    pipe = key.fileobj
                    if key.data == 2:
                        try:
                            n = os.write(pipe.fileno(), payload[:512]) if payload else 0
                            payload = payload[n:]
                        except BrokenPipeError:
                            payload = b""
                        if payload:
                            continue
                    else:
                        chunk = os.read(pipe.fileno(), 65536)
                        if chunk:
                            if not clipped and len(chunk) <= remaining:
                                streams[key.data].extend(chunk)
                                remaining -= len(chunk)
                            else:
                                clipped = True
                                other = streams[1 - key.data]
                                share = cap // 2
                                if len(other) > share:
                                    retain(other, b"", share)
                                retain(streams[key.data], chunk, cap - len(other))
                            continue
                    sel.unregister(pipe)
                    pipe.close()
            proc.wait(left())
        except subprocess.TimeoutExpired:
            expired = True
        finally:
            if expired or proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL) if group else proc.kill()
                except ProcessLookupError:
                    pass
            proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
    return (
        proc.returncode,
        *(s.decode(errors="replace") for s in streams),
        clipped,
        expired,
    )


class Bridge:
    def __init__(self, path, pool):
        self.pool = pool
        self.display = ""
        self.display_cut = False
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(path)
        self.sock.listen(32)
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.listen, daemon=True)

    def listen(self):
        while not self.done.is_set():
            conn, _ = self.sock.accept()
            if self.done.is_set():
                conn.close()
                break
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        with conn, conn.makefile("rb") as reader:
            try:
                req = json.loads(reader.readline())
                if req["method"] == "display":
                    self.display, self.display_cut = req["params"]
                    reply = {"result": None}
                else:
                    reply = {
                        "result": self.pool.call(**req["params"], cancel=self.done)
                    }
            except Exception as exc:
                reply = {
                    "error": {"code": -32000, "message": f"{type(exc).__name__}: {exc}"}
                }
            try:
                conn.sendall(
                    (compact({"jsonrpc": "2.0", "id": 1, **reply}) + "\n").encode()
                )
            except OSError:
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        with socket.socket(socket.AF_UNIX) as wake:
            wake.setblocking(False)
            try:
                wake.connect(self.sock.getsockname())
            except BlockingIOError:
                pass
        self.thread.join()
        self.sock.close()


def execute(cfg, pool, code, cwd=None, timeout_s=30, max_chars=4000):
    if not isinstance(code, str) or timeout_s <= 0 or max_chars <= 0:
        raise ValueError("expected code and positive timeout_s/max_chars")
    with tempfile.TemporaryDirectory(prefix="cm-", dir="/tmp") as tmp:
        path = tmp + "/rpc"
        with Bridge(path, pool) as bridge:
            env = dict(
                os.environ,
                PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                PYTHONUNBUFFERED="1",
                PYTHONDONTWRITEBYTECODE="1",
            )
            rc, out, err, cut, expired = capture(
                [sys.executable, "-m", "codemode_mcp.runtime"],
                data=compact(
                    [
                        {k: v for k, v in cfg.items() if k != "mcp"},
                        code,
                        path,
                        sorted(cfg.get("mcp", ())),
                    ]
                ),
                cwd=cwd,
                env=env,
                group=True,
                timeout=timeout_s,
                cap=cfg["max_capture_bytes"],
            )
        if not out and not rc:
            out = bridge.display
            cut |= bridge.display_cut
        error = "TimeoutError" if expired else None
        if rc and not error:
            last = err.rstrip().splitlines()[-1:] or [""]
            name = last[0].split(":", 1)[0]
            error = name if name.isidentifier() else "ProcessError"
        payload = out + ("\n" if out and err and not out.endswith("\n") else "") + err
        return Store(cfg).shape(payload, max_chars, error, cut), bool(error)
