"""``run --resume``: continue a queue after a crash, Ctrl-C, outage or failure.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_team as at  # noqa: E402


class Recorder:
    """Wraps the simulated client, records what each role was sent, and can blow up."""

    def __init__(self, inner, role: str, task: at.Task, fail_on: dict, seen: dict):
        self.inner, self.role, self.task, self.fail_on, self.seen = inner, role, task, fail_on, seen

    def chat(self, messages, tools=None, **kwargs):
        self.seen.setdefault((self.role, self.task.id), []).append(list(messages))
        exc = self.fail_on.get((self.role, self.task.id))
        if exc is not None:
            raise exc
        return self.inner.chat(messages, tools=tools, **kwargs)


class Factory(at.ClientFactory):
    def __init__(self, cfg, reporter, fail_on=None):
        super().__init__(cfg, reporter)
        self.fail_on = fail_on or {}
        self.seen: dict = {}

    def __call__(self, role, task):
        return Recorder(super().__call__(role, task), role, task, self.fail_on, self.seen)


class ResumeTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agent-team-resume-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("tasks", "ref", "logs", "work"):
            (self.root / name).mkdir()
        (self.root / "manager.md").write_text("# manager\n", encoding="utf-8")
        (self.root / "worker.md").write_text("# worker\n", encoding="utf-8")
        for n in (1, 2, 3):
            (self.root / "tasks" / f"p0{n}.md").write_text(
                f"---\nid: p0{n}\ntitle: Task {n}\nexpects:\n  - work/out{n}.md\n---\n\n# Task {n}\n\nDo {n}.\n",
                encoding="utf-8",
            )

    def cfg(self) -> at.Config:
        cfg = at.Config.load(self.root)
        cfg.simulate = True
        cfg.manager_prompt = self.root / "manager.md"
        cfg.worker_prompt = self.root / "worker.md"
        return cfg

    def orchestrate(self, fail_on=None):
        cfg = self.cfg()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        factory = Factory(cfg, reporter, fail_on)
        orch = at.Orchestrator(cfg, reporter, factory)
        return orch, factory

    def resume(self, *extra: str) -> int:
        return at.main(["--root", str(self.root), "--quiet", "run", "--simulate", "--resume", *extra])

    def state(self) -> dict:
        return json.loads((self.root / "logs" / at.STATE_FILE_NAME).read_text())["tasks"]

    # ------------------------------------------------------------------
    def test_ctrl_c_mid_task_then_resume_continues_at_that_task(self) -> None:
        orch, _ = self.orchestrate({("worker", "p02"): KeyboardInterrupt()})
        with self.assertRaises(KeyboardInterrupt):
            orch.run(at.discover_tasks(orch.cfg))
        state = self.state()
        self.assertEqual(state["p01"]["status"], "done")
        self.assertEqual(state["p02"]["status"], "interrupted")
        self.assertNotIn("p03", state)

        # Resume through the real CLI path, watching what the manager is told.
        seen: dict = {}
        original = at.ClientFactory.__call__

        def spy(self_, role, task):
            return Recorder(original(self_, role, task), role, task, {}, seen)

        at.ClientFactory.__call__ = spy
        try:
            self.assertEqual(self.resume(), 0)
        finally:
            at.ClientFactory.__call__ = original
        ran = sorted({tid for (_, tid) in seen})
        self.assertEqual(ran, ["p02", "p03"])  # p01 was not re-run
        p02_brief = seen[("manager", "p02")][0][1]["content"]
        self.assertIn("earlier run of this task was cut off", p02_brief)
        self.assertIn("p01: done (verified in an earlier run)", p02_brief)
        p03_brief = seen[("manager", "p03")][0][1]["content"]
        self.assertNotIn("cut off", p03_brief)
        self.assertEqual({v["status"] for v in self.state().values()}, {"done"})

    def test_endpoint_outage_is_recorded_and_resumable(self) -> None:
        orch, _ = self.orchestrate({("manager", "p02"): at.EndpointError("504 gateway", status=504)})
        with self.assertRaises(at.EndpointError):
            orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(self.state()["p02"]["status"], "error")
        self.assertEqual(self.resume(), 0)
        self.assertTrue((self.root / "work" / "out3.md").is_file())

    def test_hard_kill_leaves_running_marker_which_is_rerun(self) -> None:
        orch, _ = self.orchestrate()
        orch.run(at.discover_tasks(orch.cfg)[:1])
        # Simulate SIGKILL while p02 was in progress: only the "running" marker was written.
        at.RunState(self.cfg()).mark_running(at.discover_tasks(self.cfg())[1])
        self.assertEqual(self.state()["p02"]["status"], "running")
        before = (self.root / "logs" / "p01.log").stat().st_mtime_ns
        self.assertEqual(self.resume(), 0)
        self.assertEqual((self.root / "logs" / "p01.log").stat().st_mtime_ns, before)
        self.assertEqual(self.state()["p02"]["status"], "done")

    def test_nothing_to_do_when_everything_verified(self) -> None:
        orch, _ = self.orchestrate()
        orch.run(at.discover_tasks(orch.cfg))
        stamp = (self.root / "logs" / "p03.log").stat().st_mtime_ns
        self.assertEqual(self.resume(), 0)
        self.assertEqual((self.root / "logs" / "p03.log").stat().st_mtime_ns, stamp)

    def test_missing_evidence_or_edited_task_forces_rerun(self) -> None:
        orch, _ = self.orchestrate()
        orch.run(at.discover_tasks(orch.cfg))
        st = at.RunState(self.cfg())
        tasks = {t.id: t for t in at.discover_tasks(self.cfg())}
        self.assertTrue(st.still_verified(tasks["p01"])[0])

        (self.root / "work" / "out1.md").unlink()
        ok, why = st.still_verified(tasks["p01"])
        self.assertFalse(ok)
        self.assertIn("work/out1.md", why)

        (self.root / "logs" / "p02.log").write_text("tiny")
        self.assertIn("too small", st.still_verified(tasks["p02"])[1])

        with (self.root / "tasks" / "p03.md").open("a") as fh:
            fh.write("\nNew requirement.\n")
        self.assertIn("changed since it was verified", st.still_verified(tasks["p03"])[1])

    def test_failed_and_skipped_tasks_are_retried(self) -> None:
        tasks = at.discover_tasks(self.cfg())
        st = at.RunState(self.cfg())
        st.record(tasks[0], "failed", 2, "gate failed")
        st.record(tasks[1], "skipped", 1, "manager skipped")
        self.assertFalse(st.still_verified(tasks[0])[0])
        self.assertFalse(st.still_verified(tasks[1])[0])

    def test_resume_respects_task_filters(self) -> None:
        self.assertEqual(at.main(["--root", str(self.root), "--quiet", "run", "--simulate", "--resume",
                                  "--tasks", "p02"]), 0)
        self.assertEqual(set(self.state()), {"p02"})

    def test_state_file_is_atomic_json_and_hidden_from_agents(self) -> None:
        orch, _ = self.orchestrate()
        orch.run(at.discover_tasks(orch.cfg)[:1])
        logs = self.root / "logs"
        self.assertFalse((logs / (at.STATE_FILE_NAME + ".tmp")).exists())
        self.assertEqual(json.loads((logs / at.STATE_FILE_NAME).read_text())["version"], 1)
        cfg = self.cfg()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        chat = at.ChatSession(cfg, reporter, at.ClientFactory(cfg, reporter), "worker", session_id="ls")
        listing, _ = chat.agent.dispatch("list_dir", {"path": "logs"})
        self.assertIn("p01.log", listing)
        self.assertNotIn(at.STATE_FILE_NAME, listing)
        (logs / at.STATE_FILE_NAME).write_text("{corrupt")
        self.assertEqual(at.RunState(self.cfg()).tasks, {})  # corrupt file → start fresh, no crash

    def test_status_reports_next_unfinished_task(self) -> None:
        orch, _ = self.orchestrate()
        orch.run(at.discover_tasks(orch.cfg)[:1])
        cfg = self.cfg()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        at.cmd_status(cfg, reporter, None)
        out = "\n".join(reporter.lines)
        self.assertIn("✓ verified", out)
        self.assertIn("next unfinished task: p02", out)

    def test_bound_chat_build_counts_for_resume(self) -> None:
        cfg = self.cfg()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        task = at.discover_tasks(cfg)[0]
        chat = at.ChatSession(cfg, reporter, at.ClientFactory(cfg, reporter), "worker", task=task)
        chat.send("do p01")
        self.assertEqual(self.state()["p01"]["via"], "chat-worker")
        free = at.ChatSession(cfg, reporter, at.ClientFactory(cfg, reporter), "worker", session_id="scratch")
        free.send("anything")
        self.assertNotIn("scratch", self.state())  # free-form chats never touch the queue state


if __name__ == "__main__":
    unittest.main()
