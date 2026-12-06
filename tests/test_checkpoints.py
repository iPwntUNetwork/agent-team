"""Worker conversation checkpoints: a long task cut off mid-way continues from
its last completed round on ``run --resume`` instead of starting over.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_team as at  # noqa: E402

STEPS = 8  # file-writing rounds before the log + finish (10 rounds in total)
LOG = (
    "# Long build log\n\n## Steps\n"
    + "\n".join(f"- step {i}: wrote work/step{i}.txt and checked the contents" for i in range(STEPS))
    + "\n\n## Verification\n"
    "- Confirmed every intermediate file was written under work/.\n"
    "- Rechecked the final expected file and recorded the build evidence.\n"
    "- The worker resumed from its saved conversation and completed the same task.\n"
)


class LongWorker:
    """Deterministic multi-round worker: step N is derived from the conversation itself,
    so a restored conversation naturally continues at the right step."""

    def __init__(self, shared: dict):
        self.shared = shared

    def chat(self, messages, tools=None, **kwargs):
        self.shared["requests"].append(list(messages))
        fail = self.shared.get("fail_at")
        if fail and len(self.shared["requests"]) == fail[0]:
            raise fail[1]
        step = sum(1 for m in messages if m.get("role") == "assistant")
        self.shared["steps"].append(step)
        if step < STEPS:
            return at.tool_call_message("write_file", {"path": f"work/step{step}.txt", "content": f"step {step}\n"})
        if step == STEPS:
            return at.tool_call_message("write_log", {"content": LOG})
        return at.tool_call_message("finish_task", {"summary": "long build done", "status": "done"})


class Factory(at.ClientFactory):
    def __init__(self, cfg, reporter, shared):
        super().__init__(cfg, reporter)
        self.shared = shared

    def __call__(self, role, task):
        if role == "worker":
            return LongWorker(self.shared)
        manager = at.SimulatedLLM(role, task, self.cfg, self.reporter)
        shared = self.shared

        class Spy:
            def chat(self, messages, tools=None, **kw):
                shared["manager"].append(list(messages))
                return manager.chat(messages, tools=tools, **kw)

        return Spy()


class CheckpointTest(unittest.TestCase):
    def setUp(self) -> None:
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.pop("WORKER_CHECKPOINTS", None)
        tmp = tempfile.TemporaryDirectory(prefix="agent-team-ckpt-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("tasks", "ref", "logs", "work"):
            (self.root / name).mkdir()
        (self.root / "manager.md").write_text("# manager\n", encoding="utf-8")
        (self.root / "worker.md").write_text("# worker\n", encoding="utf-8")
        (self.root / "tasks" / "p01.md").write_text(
            "---\nid: p01\ntitle: Long build\nexpects:\n  - work/step7.txt\n---\n\n# Long build\n\nBuild it.\n",
            encoding="utf-8",
        )

    def cfg(self) -> at.Config:
        cfg = at.Config.load(self.root)
        cfg.simulate = True
        cfg.manager_prompt = self.root / "manager.md"
        cfg.worker_prompt = self.root / "worker.md"
        return cfg

    def run_queue(self, *, resume: bool, fail_at=None, cfg=None):
        cfg = cfg or self.cfg()
        shared = {"requests": [], "steps": [], "manager": [], "fail_at": fail_at}
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        orch = at.Orchestrator(cfg, reporter, Factory(cfg, reporter, shared), resume=resume)
        return orch, shared, reporter

    @property
    def ckpt(self) -> Path:
        return self.root / "logs" / at.CHECKPOINT_DIR_NAME / "p01.worker.json"

    def crash_after_five_rounds(self) -> None:
        orch, shared, _ = self.run_queue(resume=False, fail_at=(6, at.EndpointError("504 gateway", status=504)))
        with self.assertRaises(at.EndpointError):
            orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(shared["steps"], [0, 1, 2, 3, 4])

    # ------------------------------------------------------------------
    def test_cut_off_task_continues_from_last_completed_round(self) -> None:
        self.crash_after_five_rounds()
        data = json.loads(self.ckpt.read_text())
        self.assertEqual(data["rounds"], 5)
        self.assertEqual(sum(1 for m in data["history"] if m.get("role") == "assistant"), 5)

        orch, shared, reporter = self.run_queue(resume=True)
        outcomes = orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual([o.status for o in outcomes], ["done"])
        # It picked up at step 5: steps 0–4 were not redone.
        self.assertEqual(shared["steps"], [5, 6, 7, 8, 9])
        first = shared["requests"][0]
        self.assertIn("RESUMED: the run was cut off after 5 completed round(s)", first[-1]["content"])
        self.assertTrue(any(m.get("role") == "tool" and "work/step4.txt" in m["content"] for m in first))
        # The manager was told, and saw it in the worker's report.
        self.assertIn("continues that worker conversation", shared["manager"][0][1]["content"])
        report = [m["content"] for m in shared["manager"][-1] if m.get("role") == "tool"][0]
        self.assertEqual(json.loads(report)["worker_resumed_from_round"], 5)
        self.assertTrue(any("resuming the worker conversation after round 5" in line for line in reporter.lines))
        # Finished cleanly → nothing left to resume.
        self.assertFalse(self.ckpt.exists())

    def test_cli_resume_uses_checkpoint(self) -> None:
        self.crash_after_five_rounds()
        calls = []
        original = at.ClientFactory.__call__

        def factory(self_, role, task):
            if role == "worker":
                shared = {"requests": [], "steps": calls}
                return LongWorker(shared)
            return original(self_, role, task)

        at.ClientFactory.__call__ = factory
        try:
            code = at.main(["--root", str(self.root), "--quiet", "run", "--simulate", "--resume"])
        finally:
            at.ClientFactory.__call__ = original
        self.assertEqual(code, 0)
        self.assertEqual(calls, [5, 6, 7, 8, 9])

    def test_plain_run_starts_fresh_and_discards_checkpoint(self) -> None:
        self.crash_after_five_rounds()
        orch, shared, _ = self.run_queue(resume=False)
        orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(shared["steps"][0], 0)
        self.assertFalse(self.ckpt.exists())

    def test_edited_task_invalidates_checkpoint(self) -> None:
        self.crash_after_five_rounds()
        with (self.root / "tasks" / "p01.md").open("a") as fh:
            fh.write("\nAlso add tests.\n")
        orch, shared, reporter = self.run_queue(resume=True)
        orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(shared["steps"][0], 0)
        self.assertTrue(any("checkpoint not used" in line and "changed" in line for line in reporter.lines))

    def test_ctrl_c_keeps_last_completed_round(self) -> None:
        orch, shared, _ = self.run_queue(resume=False, fail_at=(4, KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(json.loads(self.ckpt.read_text())["rounds"], 3)
        orch, shared, _ = self.run_queue(resume=True)
        orch.run(at.discover_tasks(orch.cfg))
        self.assertEqual(shared["steps"], [3, 4, 5, 6, 7, 8, 9])

    def test_retries_after_a_resumed_attempt_start_fresh(self) -> None:
        self.crash_after_five_rounds()
        orch, shared, _ = self.run_queue(resume=True)
        runner_calls = []
        original_run = at.WorkerAgent.run

        def spy(agent, instructions="", checkpoint=None):
            runner_calls.append(checkpoint is not None)
            return original_run(agent, instructions, checkpoint)

        at.WorkerAgent.run = spy
        try:
            orch.run_task(at.discover_tasks(orch.cfg)[0], at.discover_tasks(orch.cfg), [], "m", "w")
            # a second delegation inside the same task must not reuse the checkpoint
            worker = at.WorkerAgent(orch.cfg, LongWorker(shared), None, orch.sandbox,
                                    at.discover_tasks(orch.cfg)[0], orch.reporter, "w")
            worker.run("again")
        finally:
            at.WorkerAgent.run = original_run
        self.assertEqual(runner_calls, [True, False])

    def test_checkpoints_can_be_disabled(self) -> None:
        os.environ["WORKER_CHECKPOINTS"] = "false"
        cfg = self.cfg()
        self.assertFalse(cfg.worker_checkpoints)
        orch, _, _ = self.run_queue(resume=False, fail_at=(6, at.EndpointError("x", status=504)), cfg=cfg)
        with self.assertRaises(at.EndpointError):
            orch.run(at.discover_tasks(cfg))
        self.assertFalse(self.ckpt.exists())

    def test_images_are_not_stored_in_checkpoints(self) -> None:
        history = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "look"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        ]
        safe = at._checkpoint_safe(history)
        self.assertNotIn("base64", json.dumps(safe))
        self.assertIn("image_url", json.dumps(history))  # original untouched

    def test_chat_sessions_never_write_checkpoints(self) -> None:
        cfg = self.cfg()
        reporter = at.Reporter(cfg.logs_dir, quiet=True)
        chat = at.ChatSession(cfg, reporter, at.ClientFactory(cfg, reporter), "worker",
                              task=at.discover_tasks(cfg)[0])
        chat.send("go")
        self.assertFalse((self.root / "logs" / at.CHECKPOINT_DIR_NAME).exists())


if __name__ == "__main__":
    unittest.main()
