"""Interactive chat mode (``agent_team.py --chat``).

A small scripted OpenAI-compatible server stands in for the models, so every
tool call travels over real HTTP, is executed by the real agent code, and its
result is sent back to the model on the next request.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_team as at  # noqa: E402

MANAGER_MODEL = "chat-manager"
WORKER_MODEL = "chat-worker"

LOG_BODY = (
    "# Build log\n\n"
    "## What was done\n"
    "- Read the request and the existing work/ directory.\n"
    "- Wrote work/hello.py, a small script that prints a greeting.\n"
    "- Kept the implementation limited to the requested standard-library script.\n\n"
    "## Verification\n"
    "- Inspected the written file; it contains the expected print statement.\n"
    "- Checked the output path and confirmed the deliverable exists in work/.\n"
    "- Reviewed the final contents for accidental extra files or unrelated changes.\n"
    "- The output is deterministic and prints one greeting followed by a newline.\n\n"
    "## Files\n- work/hello.py — greeting script\n\n"
    "## Limitations\n- This scripted test validates the tool and verification workflow; it does not make network calls.\n"
)

# A tool-call trail line exactly as `run` prints it:
#   2026-12-02 14:28:08 [worker] p01 → read_file({"path": "tasks/p01.md"})
TRAIL = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[(manager|worker)\] (\S+) → (\w+)\((\{.*)\)$"
)

ENV_PREFIXES = {
    "MANAGER", "WORKER", "IMAGE", "HTTP", "AGENT", "STREAM", "RETRY", "PREFLIGHT",
    "MAX", "MIN", "TASKS", "WORK", "LOGS", "REF", "ALLOW", "SHELL", "CONTINUE", "REQUIRE",
}


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


class ChatState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.skip_log = False  # worker "forgets" the log -> gate must fail


class ScriptedHandler(BaseHTTPRequestHandler):
    state: ChatState
    protocol_version = "HTTP/1.1"

    def log_message(self, *args, **kwargs):  # silence
        pass

    def _send(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith("/models"):
            self._send({"data": [{"id": MANAGER_MODEL}, {"id": WORKER_MODEL}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.state.requests.append(payload)
        messages = payload.get("messages", [])
        # Index of the most recent plain-text user message = the current request.
        last_user = max(
            (i for i, m in enumerate(messages) if m.get("role") == "user" and isinstance(m.get("content"), str)),
            default=0,
        )
        request = messages[last_user].get("content", "") if messages else ""
        step = sum(1 for m in messages[last_user + 1:] if m.get("role") == "assistant")
        sid = re.search(r"(?:Task id|Current task): (\S+)", _text(messages[0].get("content")))
        sid = sid.group(1) if sid else "unknown"

        if "hello?" in request:
            self._send({"choices": [{"message": {"role": "assistant", "content": f"Hi! I am the {payload['model']}."}}]})
            return
        if payload.get("model") == MANAGER_MODEL:
            script = [
                ("send_task_to_worker", {"instructions": "Write work/hello.py and log it."}),
                ("read_file", {"path": f"logs/{sid}.log"}),
                ("finish_task", {"verdict": "pass", "notes": "hello.py and log verified"}),
            ]
        else:
            script = [
                ("list_dir", {"path": "work"}),
                ("write_file", {"path": "work/hello.py", "content": "print('hello from chat')\n"}),
                ("read_file", {"path": "work/hello.py"}),
            ]
            if not self.state.skip_log:
                script.append(("write_log", {"content": LOG_BODY}))
            script.append(("finish_task", {"summary": "hello.py written", "status": "done"}))
        name, args = script[min(step, len(script) - 1)]
        call = {"id": f"call_{len(self.state.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}
        narration = "Let me look at work/ first." if step == 0 else ""
        self._send({"choices": [{"message": {"role": "assistant", "content": narration, "tool_calls": [call]}}]})


class ChatServer:
    def __init__(self) -> None:
        self.state = ChatState()
        handler = type("BoundScriptedHandler", (ScriptedHandler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/v1"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class ChatTestBase(unittest.TestCase):
    def setUp(self) -> None:
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for key in [k for k in os.environ if k.split("_")[0] in ENV_PREFIXES]:
            os.environ.pop(key, None)
        self.server = ChatServer()
        self.addCleanup(self.server.stop)
        tmp = tempfile.TemporaryDirectory(prefix="agent-team-chat-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("tasks", "ref", "logs", "work"):
            (self.root / name).mkdir()
        (self.root / "manager.md").write_text("# MANAGER\n\nDelegate and verify.\n", encoding="utf-8")
        (self.root / "worker.md").write_text("# WORKER\n\nDo the work.\n", encoding="utf-8")
        (self.root / "tasks" / "p01.md").write_text(
            "---\nid: p01\ntitle: Hello script\nexpects:\n  - work/hello.py\n---\n\n# Hello\n\nWrite work/hello.py.\n",
            encoding="utf-8",
        )
        url = self.server.base_url
        (self.root / ".env").write_text(
            f"MANAGER_BASE_URL={url}\nMANAGER_API_KEY=k\nMANAGER_MODEL={MANAGER_MODEL}\n"
            f"WORKER_BASE_URL={url}\nWORKER_API_KEY=k\nWORKER_MODEL={WORKER_MODEL}\n"
            "STREAM=false\nMAX_TASK_ATTEMPTS=2\n",
            encoding="utf-8",
        )

    def config(self) -> at.Config:
        cfg = at.Config.load(self.root)
        cfg.root = self.root
        cfg.tasks_dir = self.root / "tasks"
        cfg.ref_dir = self.root / "ref"
        cfg.logs_dir = self.root / "logs"
        cfg.work_dir = self.root / "work"
        cfg.manager_prompt = self.root / "manager.md"
        cfg.worker_prompt = self.root / "worker.md"
        cfg.stream = False
        return cfg

    def session(self, role: str, **kwargs) -> at.ChatSession:
        cfg = self.config()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        return at.ChatSession(cfg, reporter, at.ClientFactory(cfg, reporter), role, **kwargs)

    @staticmethod
    def trail(session: at.ChatSession) -> list[tuple[str, str, str, dict]]:
        out = []
        for line in session.reporter.lines:
            match = TRAIL.match(line)
            if match:
                role, sid, name, raw = match.groups()
                out.append((role, sid, name, raw))
        return out


class TestWorkerChat(ChatTestBase):
    def test_conversation_then_build_with_real_tools(self) -> None:
        chat = self.session("worker", session_id="demo")

        reply = chat.send("hello? who are you")
        self.assertEqual(reply, f"Hi! I am the {WORKER_MODEL}.")
        self.assertFalse((self.root / "work" / "hello.py").exists())
        self.assertEqual(self.trail(chat), [])

        chat.send("please build a hello script")
        hello = self.root / "work" / "hello.py"
        self.assertEqual(hello.read_text(), "print('hello from chat')\n")
        self.assertIn("## What was done", (self.root / "logs" / "demo.log").read_text())
        self.assertEqual(chat.builds_ok, 1)

        # Same structural trail as `run`: timestamp [worker] <id> → tool({...json})
        names = [(role, sid, name) for role, sid, name, _ in self.trail(chat)]
        self.assertEqual(
            names,
            [("worker", "demo", n) for n in ("list_dir", "write_file", "read_file", "write_log", "finish_task")],
        )
        read_line = next(line for line in chat.reporter.lines if "→ read_file(" in line)
        self.assertTrue(read_line.endswith('[worker] demo → read_file({"path": "work/hello.py"})'), read_line)
        self.assertTrue(any("demo verified" in line for line in chat.reporter.lines))

        # Tool results were really returned to the model on the following request.
        last = self.server.state.requests[-1]["messages"]
        tool_results = [m["content"] for m in last if m.get("role") == "tool"]
        self.assertTrue(any("print('hello from chat')" in r for r in tool_results), tool_results)
        self.assertTrue(any("wrote work/hello.py" in r for r in tool_results), tool_results)

        # Conversation continues after the build, with the gate result fed back.
        chat.send("hello? still there")
        follow_up = self.server.state.requests[-1]["messages"][-1]["content"]
        self.assertIn("verification gate after your last finish_task: PASSED", follow_up)

        transcript = (self.root / "logs" / "demo.chat.md").read_text()
        self.assertIn("please build a hello script", transcript)
        self.assertIn(f"Hi! I am the {WORKER_MODEL}.", transcript)

    def test_bound_task_uses_task_id_and_expects(self) -> None:
        cfg = self.config()
        task = next(t for t in at.discover_tasks(cfg) if t.id == "p01")
        chat = self.session("worker", task=task)
        chat.send("do the task")
        self.assertEqual({sid for _, sid, _, _ in self.trail(chat)}, {"p01"})
        self.assertTrue((self.root / "logs" / "p01.log").is_file())
        self.assertEqual(chat.builds_ok, 1)
        system = self.server.state.requests[0]["messages"][0]["content"]
        self.assertIn("----- TASK BEGIN -----", system)
        self.assertIn("Interactive chat mode", system)

    def test_gate_failure_is_reported_and_fed_back(self) -> None:
        self.server.state.skip_log = True
        chat = self.session("worker", session_id="nolog")
        chat.send("build it")
        self.assertEqual(chat.builds_failed, 1)
        self.assertTrue(any("build not verified" in line for line in chat.reporter.lines))
        chat.send("hello? what went wrong")
        follow_up = self.server.state.requests[-1]["messages"][-1]["content"]
        self.assertIn("FAILED", follow_up)
        self.assertIn("log file logs/nolog.log is missing", follow_up)

    def test_sandbox_still_applies(self) -> None:
        chat = self.session("worker", session_id="sbx")
        with self.assertRaises(at.ToolError):
            chat.agent.dispatch("write_file", {"path": "tasks/evil.md", "content": "x"})
        self.assertFalse((self.root / "tasks" / "evil.md").exists())

    def test_endpoint_error_rolls_back_turn_and_keeps_session(self) -> None:
        chat = self.session("worker", session_id="down")
        before = list(chat.agent.history)

        class Broken:
            def chat(self, *_a, **_k):
                raise at.EndpointError("503 upstream unavailable", status=503)

        good = chat.agent.client
        chat.agent.client = Broken()
        self.assertEqual(chat.send("build it"), "")
        self.assertEqual(chat.agent.history, before)
        self.assertEqual(chat.endpoint_errors, 1)
        chat.agent.client = good
        self.assertEqual(chat.send("hello? back?"), f"Hi! I am the {WORKER_MODEL}.")


class TestLongTurnCutOff(ChatTestBase):
    """Long builds (e.g. WORKER_MAX_ROUNDS=100) must not lose context on a cut-off."""

    def _flaky(self, chat, fail_on_call: int, exc: BaseException):
        real = chat.agent.client
        calls = {"n": 0}

        class Flaky:
            def chat(self, *a, **k):
                calls["n"] += 1
                if calls["n"] == fail_on_call:
                    raise exc
                return real.chat(*a, **k)

        chat.agent.client = Flaky()
        return real

    def test_endpoint_error_keeps_completed_rounds(self) -> None:
        chat = self.session("worker", session_id="long")
        real = self._flaky(chat, 3, at.EndpointError("504 gateway", status=504))
        chat.send("build a hello script")
        # rounds 1 (list_dir) and 2 (write_file) completed before the 3rd request failed
        hist = chat.agent.history
        self.assertEqual(hist[-1]["role"], "tool")
        self.assertEqual(sum(1 for m in hist if m.get("role") == "assistant"), 2)
        self.assertTrue((self.root / "work" / "hello.py").is_file())
        chat.agent.client = real
        chat.send("continue")
        sent = self.server.state.requests[-1]["messages"]
        operator = [m["content"] for m in sent if m.get("role") == "user" and isinstance(m.get("content"), str)]
        self.assertIn("cut off by an endpoint error after 2 completed tool round(s)", operator[-1])
        self.assertTrue(operator[-1].endswith("continue"))
        self.assertEqual(chat.builds_ok, 1)  # it picked up from round 3 and finished the build
        # the earlier tool results are still in what the model sees
        self.assertTrue(any(m.get("role") == "tool" and "wrote work/hello.py" in m["content"] for m in sent))

    def test_ctrl_c_mid_tool_execution_drops_only_the_unfinished_round(self) -> None:
        chat = self.session("worker", session_id="cc")
        original = chat.agent.dispatch
        calls = {"n": 0}

        def dispatch(name, args):
            calls["n"] += 1
            if calls["n"] == 3:  # interrupted while running round 3's tool
                raise KeyboardInterrupt
            return original(name, args)

        chat.agent.dispatch = dispatch
        chat.send("build a hello script")
        hist = chat.agent.history
        # round 3's assistant message (whose tool never returned) is gone; history stays API-valid
        self.assertEqual(sum(1 for m in hist if m.get("role") == "assistant"), 2)
        for i, m in enumerate(hist):
            for call in m.get("tool_calls") or []:
                self.assertTrue(any(h.get("tool_call_id") == call["id"] for h in hist[i + 1:]))
        self.assertTrue(any("kept 2 completed tool round(s)" in line for line in chat.reporter.lines))


class TestManagerChat(ChatTestBase):
    def test_manager_delegates_build_to_worker_and_verifies(self) -> None:
        chat = self.session("manager", session_id="mgr")
        self.assertEqual(chat.send("hello? plan?"), f"Hi! I am the {MANAGER_MODEL}.")

        reply = chat.send("build a hello script")
        self.assertIn("verdict pass", reply)
        self.assertEqual(chat.builds_ok, 1)
        self.assertTrue((self.root / "work" / "hello.py").is_file())

        names = [(role, name) for role, _, name, _ in self.trail(chat)]
        self.assertEqual(names[0], ("manager", "send_task_to_worker"))
        self.assertIn(("worker", "write_file"), names)
        self.assertIn(("worker", "write_log"), names)
        self.assertEqual(names[-2:], [("manager", "read_file"), ("manager", "finish_task")])
        # worker lines are nested between the manager's delegation and its verification
        first_worker = names.index(("worker", "list_dir"))
        self.assertGreater(first_worker, 0)

        # The manager received the worker's report as the real tool result.
        manager_requests = [r for r in self.server.state.requests if r["model"] == MANAGER_MODEL]
        tool_results = [m["content"] for m in manager_requests[-1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(any('"worker_finalised": true' in r for r in tool_results), tool_results)

    def test_manager_pass_is_overruled_by_gate_and_retried(self) -> None:
        self.server.state.skip_log = True
        chat = self.session("manager", session_id="strict")
        reply = chat.send("build a hello script")
        self.assertIn("not verified after 2 attempt(s)", reply)
        self.assertEqual(chat.builds_failed, 1)
        self.assertTrue(any("attempt 2/2 for strict" in line for line in chat.reporter.lines))


class TestChatLoopAndCli(ChatTestBase):
    def test_loop_commands_and_eof(self) -> None:
        chat = self.session("worker", session_id="loop")
        lines = iter(["/help", "hello? \\", "there", "/status", "/reset", "/nope", "/exit", "never read"])
        chat.loop(read=lambda _prompt: next(lines))
        out = "\n".join(chat.reporter.lines)
        self.assertIn("/reset", out)  # help text
        self.assertIn("session loop · role worker", out)
        self.assertIn("conversation reset", out)
        self.assertIn("unknown command /nope", out)
        self.assertEqual(len(chat.agent.history), 1)  # reset left only the system prompt
        self.assertEqual(next(lines), "never read")
        # the continued line reached the model as one message
        self.assertEqual(self.server.state.requests[-1]["messages"][-1]["content"], "hello? \nthere")

        eof_chat = self.session("worker", session_id="eof")

        def eof(_prompt):
            raise EOFError

        eof_chat.loop(read=eof)
        self.assertTrue(any("chat ended" in line for line in eof_chat.reporter.lines))

    def test_cli_chat_flag_one_shot_over_http(self) -> None:
        code = at.main(["--root", str(self.root), "--quiet", "--chat", "worker", "--session", "cli",
                        "-m", "hello? hi", "-m", "build it"])
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "logs" / "cli.log").is_file())
        self.assertTrue((self.root / "work" / "hello.py").is_file())

    def test_cli_chat_subcommand_and_simulate(self) -> None:
        code = at.main(["--root", str(self.root), "--quiet", "chat", "worker", "--simulate",
                        "--task", "p01", "-m", "go"])
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "logs" / "p01.log").is_file())
        code = at.main(["--root", str(self.root), "--quiet", "--chat", "m", "--simulate",
                        "--session", "simmgr", "-m", "build"])
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "logs" / "simmgr.log").is_file())

    def test_cli_rejects_bad_role_and_task(self) -> None:
        self.assertEqual(at.main(["--root", str(self.root), "--quiet", "--chat", "boss", "-m", "x"]), 2)
        self.assertEqual(
            at.main(["--root", str(self.root), "--quiet", "--chat", "worker", "--task", "p99", "-m", "x"]), 2
        )

    def test_worker_chat_only_validates_the_worker_endpoint(self) -> None:
        env = (self.root / ".env").read_text().replace(
            f"MANAGER_BASE_URL={self.server.base_url}", "MANAGER_BASE_URL=ftp://not-http"
        )
        (self.root / ".env").write_text(env)
        os.environ.pop("MANAGER_BASE_URL", None)
        self.assertEqual(at.main(["--root", str(self.root), "--quiet", "--chat", "worker", "-m", "hello?"]), 0)
        os.environ.pop("MANAGER_BASE_URL", None)
        self.assertEqual(at.main(["--root", str(self.root), "--quiet", "--chat", "manager", "-m", "hello?"]), 2)

    def test_no_command_and_no_chat_is_a_usage_error(self) -> None:
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
            at.main(["--root", str(self.root), "--quiet"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
