import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from codemode_mcp.agents import Agents, Herdr
from codemode_mcp.executor import execute
from test_gateway import Fixture


class Runners(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg["agents"] = {
            name: self.profile(name) for name in ("pi", "opencode", "codex", "helper")
        }
        self.agents = Agents(self.cfg)

    def profile(self, name):
        return {
            "command": [
                sys.executable,
                str(Path(__file__).with_name("fake_runner.py")),
                name,
            ],
            "env": {"FIXTURE_DIR": str(self.dir)},
            "unset_env": ["STRIP_ME"],
        }

    def recorded(self):
        kind, args, cwd, scrub = json.loads((self.dir / "argv.json").read_text())
        self.assertIsNone(scrub)
        self.assertEqual(Path(cwd).resolve(), self.dir.resolve())
        return args

    def test_codex_fidelity(self):
        with patch.dict(os.environ, STRIP_ME="yes"):
            result = self.agents.run(
                "codex",
                "a b",
                cwd=self.dir,
                model="M",
                effort="high",
                service_tier="fast",
                sandbox="S",
                profile="P",
                output_schema="schema",
                ephemeral=True,
                skip_git_repo_check=True,
                config=["a=1", "b=2"],
                images=["first", "second"],
                extra_args=["--future", "x y"],
            )
        self.assertEqual(result, "final answer")
        args = self.recorded()
        self.assertEqual(
            args[2:],
            [
                "--color",
                "never",
                "-c",
                'model_reasoning_effort="high"',
                "-c",
                'service_tier="fast"',
                "-m",
                "M",
                "-s",
                "S",
                "-p",
                "P",
                "--output-schema",
                "schema",
                "--ephemeral",
                "--skip-git-repo-check",
                "-c",
                "a=1",
                "-c",
                "b=2",
                "-i",
                "first",
                "-i",
                "second",
                "-C",
                str(self.dir.resolve()),
                "--future",
                "x y",
                "a b",
            ],
        )
        self.assertEqual(args[0], "-o")
        self.assertEqual(Path(args[1]).read_text(), "final answer")
        (status,) = self.agents.status()
        self.assertEqual(status["milestone"], "Validated input")
        self.assertIn("stderr noise", self.agents.tail(status["id"]))

    def test_pi_fidelity(self):
        key = self.agents.start(
            "pi",
            "ask",
            cwd=self.dir,
            model="M",
            provider="P",
            thinking="low",
            tools=["read", "find"],
            exclude_tools="write",
            no_tools=True,
            no_builtin_tools=True,
            session="session",
            session_id="id",
            no_session=True,
            no_extensions=True,
            no_skills=True,
            no_mcp=True,
            no_context_files=True,
            offline=True,
            mode="json",
            append_system_prompt="more",
            extra_args=["--future"],
        )
        self.assertEqual(self.agents.wait(key)["state"], "done")
        self.assertEqual(self.agents.read(key), "final answer")
        self.assertEqual(self.agents.status(key)["milestone"], "search")
        self.assertEqual(
            self.recorded(),
            [
                "--no-themes",
                "--no-prompt-templates",
                "--model",
                "M",
                "--provider",
                "P",
                "--thinking",
                "low",
                "-t",
                "read,find",
                "-xt",
                "write",
                "-nt",
                "-nbt",
                "--session",
                "session",
                "--session-id",
                "id",
                "--no-session",
                "-ne",
                "-ns",
                "--no-mcp",
                "-nc",
                "--offline",
                "--mode",
                "json",
                "--append-system-prompt",
                "more",
                "--future",
                "ask",
            ],
        )

    def test_opencode_fidelity(self):
        result = self.agents.run(
            "opencode",
            "ask",
            cwd=self.dir,
            model="M",
            agent="A",
            session="s",
            continue_last=True,
            fork=True,
            worktree="tree",
            files=["a", "b"],
            title="hello",
            thinking=True,
            auto=True,
            server="address",
            extra_args=["--future"],
        )
        self.assertEqual(result, "final answer")
        self.assertEqual(self.agents.status()[0]["milestone"], "read")
        self.assertEqual(
            self.recorded(),
            [
                "--archived",
                "--format",
                "json",
                "-m",
                "M",
                "--agent",
                "A",
                "-s",
                "s",
                "-c",
                "--fork",
                "-w",
                "tree",
                "-f",
                "a",
                "-f",
                "b",
                "--title",
                "hello",
                "--thinking",
                "--auto",
                "--server",
                "address",
                "--future",
                "ask",
            ],
        )

    def test_custom_runner_and_stop(self):
        spec = self.cfg["agents"]["helper"]
        spec.update(
            flags={"model": "--model"},
            default_flags=["fixed"],
            milestone_regex="(final answer)",
        )
        self.assertEqual(
            self.agents.run("helper", "ask", cwd=self.dir, model="M"), "final answer"
        )
        self.assertEqual(self.recorded(), ["fixed", "--model", "M", "ask"])
        key = self.agents.start("helper", "ask", cwd=self.dir, extra_args=["--slow"])
        with self.assertRaises(TimeoutError):
            self.agents.wait(key, timeout_s=0.01)
        self.assertEqual(self.agents.stop(key)["state"], "stopped")

    def test_template_does_not_rewrite_passthrough(self):
        spec = self.cfg["agents"]["helper"]
        spec["command"] += ["{prompt}", "{cwd}"]
        self.agents.run(
            "helper", "literal {cwd}", cwd=self.dir, extra_args=["{final}", "{prompt}"]
        )
        self.assertEqual(
            self.recorded(),
            ["literal {cwd}", str(self.dir.resolve()), "{final}", "{prompt}"],
        )

    def test_herdr(self):
        self.cfg["cli"] = {"herdr": self.profile("herdr")}
        h = Herdr(self.cfg)
        self.assertEqual(
            h.list(status="idle"),
            [
                dict(
                    name="demo",
                    pane="p",
                    agent="pi",
                    status="idle",
                    cwd="/work",
                    title="title",
                )
            ],
        )
        self.assertIn("result", h.list(raw=True))
        screen = self.dir / "screen"
        screen.write_text("\x1b[32m│ first\x1b[0m\n────\n⠋ Working\nsecond")
        self.assertEqual(h.read("p"), "first\nsecond")
        self.assertEqual(Herdr(self.cfg).read("p"), "[unchanged]")
        self.assertEqual(h.read("q"), "first\nsecond")
        screen.write_text("second\nthird")
        self.assertEqual(
            h.prompt("p", "ask", wait=True, until=["idle", "done"], timeout_ms=80),
            "third",
        )
        self.assertEqual(
            json.loads((self.dir / "action.json").read_text()),
            [
                "agent",
                "prompt",
                "p",
                "ask",
                "--wait",
                "--until",
                "idle",
                "--until",
                "done",
                "--timeout",
                "80",
            ],
        )
        self.assertEqual(h.wait("p"), "[unchanged]")
        self.assertEqual(h.send_keys("p", "esc", "enter"), "")
        self.assertTrue((Path(self.cfg["spill_dir"]) / "pane_cursors.json").exists())
        screen.write_text("new" * 500)
        out = h.read("p", max_chars=120)
        self.assertLessEqual(len(out), 120)
        self.assertEqual(h.store.get(re.search(r"spill=(\w+)", out)[1]), "new" * 500)
        # Short new line appended after a large scrollback must return cleanly without false truncation.
        screen.write_text("new" * 500 + "\ndone")
        self.assertEqual(h.read("p", max_chars=120), "done")

    def test_qrun_exit(self):
        config = self.dir / "config.json"
        config.write_text(json.dumps(self.cfg))
        p = subprocess.run(
            [
                sys.executable,
                "-m",
                "codemode_mcp",
                "--config",
                str(config),
                "qrun",
                "--max-chars",
                "120",
                "--",
                sys.executable,
                "-c",
                "print('x'*5000);exit(17)",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 17)
        self.assertIn("spill=", p.stderr)
        self.assertLessEqual(len(p.stderr), 120)

    def test_async_handle_survives_caller(self):
        server = self.server()
        key, error = execute(
            self.cfg, server.pool, "agents.start('helper','ask')", cwd=self.dir
        )
        self.assertFalse(error, key)
        code = (
            f"key={key.strip()!r}; emit([agents.wait(key)['state'],agents.read(key)])"
        )
        result, error = execute(self.cfg, server.pool, code, cwd=self.dir)
        self.assertFalse(error, result)
        self.assertEqual(json.loads(result), ["done", "final answer"])
        self.recorded()
