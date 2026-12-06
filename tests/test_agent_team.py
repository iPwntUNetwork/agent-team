"""Unit and integration tests for agent_team.py (standard library only).

Run with:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_team as at  # noqa: E402


def make_config(root: Path) -> at.Config:
    cfg = at.Config.load(root)
    cfg.root = root
    cfg.tasks_dir = root / "tasks"
    cfg.ref_dir = root / "ref"
    cfg.logs_dir = root / "logs"
    cfg.work_dir = root / "work"
    cfg.manager_prompt = root / "manager.md"
    cfg.worker_prompt = root / "worker.md"
    cfg.ensure_dirs()
    return cfg


class TempProject(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-team-test-")
        self.root = Path(self._tmp.name)
        self.cfg = make_config(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestDoctor(TempProject):
    def test_accept_timeout_and_log_floor_are_configurable(self) -> None:
        with patch.dict(os.environ, {"ACCEPT_TIMEOUT": "12.5", "MIN_LOG_BYTES": "700"}):
            cfg = at.Config.load(self.root)
        self.assertEqual(cfg.accept_timeout, 12.5)
        self.assertEqual(cfg.min_log_bytes, 700)

    def test_missing_go_is_a_clear_doctor_failure_and_config_is_reported(self) -> None:
        reporter = at.Reporter(self.cfg.logs_dir, quiet=True)
        with patch.object(at.shutil, "which", return_value=None):
            code = at.cmd_doctor(self.cfg, reporter, argparse.Namespace(ping=False))

        output = "\n".join(reporter.lines)
        self.assertNotEqual(code, 0)
        self.assertIn("go is not installed or not found on PATH", output)
        self.assertIn("400", output)
        self.assertIn("300s", output)

    def test_doctor_checks_go_version_and_ollama_model_names(self) -> None:
        self.cfg.manager.model = "manager-model"
        self.cfg.worker.model = "worker-model"
        reporter = at.Reporter(self.cfg.logs_dir, quiet=True)

        def which(command: str) -> str:
            return command

        def run(command, **kwargs):
            if command[0] == "go":
                return at.subprocess.CompletedProcess(
                    command, 0, stdout="go version go1.21.13 linux/amd64\n", stderr=""
                )
            return at.subprocess.CompletedProcess(
                command,
                0,
                stdout="NAME ID SIZE MODIFIED\nmanager-model abc 1GB 1 day ago\n",
                stderr="",
            )

        with patch.object(at.shutil, "which", side_effect=which), patch.object(
            at.subprocess, "run", side_effect=run
        ):
            code = at.cmd_doctor(self.cfg, reporter, argparse.Namespace(ping=False))

        output = "\n".join(reporter.lines)
        self.assertNotEqual(code, 0)
        self.assertIn("Go 1.22 or newer is required", output)
        self.assertIn("worker-model", output)
        self.assertIn("ollama list", output)


class TestTaskParsing(TempProject):
    def test_front_matter_and_expects(self) -> None:
        path = self.cfg.tasks_dir / "P07.md"
        path.write_text(
            "---\n"
            "id: p07\n"
            "title: Build the thing\n"
            "expects:\n"
            "  - work/a.md\n"
            "  - work/img/*.png\n"
            "---\n\n# Build the thing\n\nDo it.\n",
            encoding="utf-8",
        )
        task = at.Task.from_file(path)
        self.assertEqual(task.id, "p07")
        self.assertEqual(task.title, "Build the thing")
        self.assertEqual(task.expects, ["work/a.md", "work/img/*.png"])
        self.assertIn("Do it.", task.prompt_block())
        self.assertEqual(task.log_path_name, "p07.log")

    def test_id_defaults_to_filename_and_title_to_heading(self) -> None:
        path = self.cfg.tasks_dir / "P02.md"
        path.write_text("---\nwork: false\n---\n\n# Refactor\n\nBody\n", encoding="utf-8")
        task = at.Task.from_file(path)
        self.assertEqual(task.id, "p02")
        self.assertEqual(task.title, "Refactor")
        self.assertEqual(task.expects, [])

    def test_comma_separated_expects(self) -> None:
        path = self.cfg.tasks_dir / "p03.md"
        path.write_text(
            "---\nid: p03\nexpects: work/a.md, work/b.md\n---\n\n# T\n",
            encoding="utf-8",
        )
        self.assertEqual(at.Task.from_file(path).expects, ["work/a.md", "work/b.md"])

    def test_empty_accept_is_rejected_at_load_with_filename(self) -> None:
        path = self.cfg.tasks_dir / "empty_accept.md"
        path.write_text("---\nid: p04\naccept:\n---\n\n# Empty accept\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, path.name):
            at.Task.from_file(path)

    def test_task_without_outputs_accept_or_work_false_is_rejected(self) -> None:
        path = self.cfg.tasks_dir / "no_gate.md"
        path.write_text("# No gate\n\nNo output is declared.\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, path.name):
            at.Task.from_file(path)

    def test_discovery_is_naturally_sorted(self) -> None:
        for name in ("p10.md", "p02.md", "p01.md"):
            (self.cfg.tasks_dir / name).write_text(
                f"---\nwork: false\n---\n# {name}\n", encoding="utf-8"
            )
        tasks = at.discover_tasks(self.cfg)
        self.assertEqual([t.id for t in tasks], ["p01", "p02", "p10"])

    def test_new_task_scaffold_loads_with_a_required_deliverable(self) -> None:
        reporter = at.Reporter(self.cfg.logs_dir, quiet=True)
        code = at.cmd_new_task(
            self.cfg, reporter, argparse.Namespace(id="p07", title="New task")
        )
        self.assertEqual(code, 0)
        task = at.Task.from_file(self.cfg.tasks_dir / "P07.md")
        self.assertEqual(task.expects, ["work/p07_output.md"])

    def test_duplicate_ids_rejected(self) -> None:
        (self.cfg.tasks_dir / "p01.md").write_text(
            "---\nid: same\nwork: false\n---\n# a\n", encoding="utf-8"
        )
        (self.cfg.tasks_dir / "p02.md").write_text(
            "---\nid: same\nwork: false\n---\n# b\n", encoding="utf-8"
        )
        with self.assertRaises(SystemExit):
            at.discover_tasks(self.cfg)


class TestSandbox(TempProject):
    def setUp(self) -> None:
        super().setUp()
        self.sandbox = at.Sandbox(self.cfg.root, [self.cfg.work_dir, self.cfg.logs_dir])

    def test_relative_paths_resolve_inside_root(self) -> None:
        self.assertEqual(self.sandbox.resolve("work/x.png"), self.cfg.work_dir / "x.png")

    def test_escape_rejected(self) -> None:
        with self.assertRaises(at.ToolError):
            self.sandbox.resolve("../outside.txt")

    def test_write_outside_work_rejected(self) -> None:
        with self.assertRaises(at.ToolError):
            self.sandbox.resolve("ref/evil.txt", write=True)
        with self.assertRaises(at.ToolError):
            self.sandbox.resolve("agent_team.py", write=True)

    def test_write_inside_work_allowed(self) -> None:
        path = self.sandbox.resolve("work/sub/file.md", write=True)
        self.assertTrue(str(path).startswith(str(self.cfg.work_dir)))

    def test_write_file_refuses_ref_and_allows_proteus_worktree(self) -> None:
        worker = at.WorkerAgent(
            self.cfg,
            None,
            None,
            self.sandbox,
            at.Task("p01", self.cfg.tasks_dir / "p01.md", "Path test", ""),
            at.Reporter(self.cfg.logs_dir, quiet=True),
            "",
        )
        with self.assertRaises(at.ToolError):
            worker._write_file("ref/README.md", "must stay read-only\n")

        result = worker._write_file("work/proteus/x.go", "package x\n")
        self.assertIn("wrote work/proteus/x.go", result)
        self.assertEqual(
            (self.cfg.work_dir / "proteus" / "x.go").read_text(encoding="utf-8"),
            "package x\n",
        )


class TestVerification(TempProject):
    def _task(self, expects: list[str] | None = None) -> at.Task:
        path = self.cfg.tasks_dir / "p01.md"
        path.write_text(
            "---\naccept: echo accepted\n---\n\n# Task\n\nDo something.\n", encoding="utf-8"
        )
        task = at.Task.from_file(path)
        task.expects = expects or []
        return task

    def test_missing_log_fails(self) -> None:
        task = self._task()
        (self.cfg.work_dir / "out.md").write_text("x", encoding="utf-8")
        gate = at.verify_task(self.cfg, task, {})
        self.assertFalse(gate.ok)
        self.assertTrue(any("missing" in r for r in gate.reasons))

    def test_short_log_fails(self) -> None:
        task = self._task()
        (self.cfg.logs_dir / "p01.log").write_text("done", encoding="utf-8")
        (self.cfg.work_dir / "out.md").write_text("x", encoding="utf-8")
        gate = at.verify_task(self.cfg, task, {})
        self.assertFalse(gate.ok)
        self.assertTrue(any("too small" in r for r in gate.reasons))

    def test_log_without_work_output_fails(self) -> None:
        task = self._task()
        (self.cfg.logs_dir / "p01.log").write_text("x" * 500, encoding="utf-8")
        gate = at.verify_task(self.cfg, task, {})
        self.assertFalse(gate.ok)
        self.assertTrue(any("no new or changed files" in r for r in gate.reasons))

    def test_unchanged_work_fails(self) -> None:
        task = self._task()
        (self.cfg.logs_dir / "p01.log").write_text("x" * 500, encoding="utf-8")
        existing = self.cfg.work_dir / "old.md"
        existing.write_text("old", encoding="utf-8")
        before = at.snapshot_dir(self.cfg.work_dir)
        gate = at.verify_task(self.cfg, task, before)
        self.assertFalse(gate.ok)

    def test_pass_with_log_and_new_work(self) -> None:
        task = self._task()
        (self.cfg.logs_dir / "p01.log").write_text("x" * 500, encoding="utf-8")
        (self.cfg.work_dir / "out.md").write_text("fresh", encoding="utf-8")
        gate = at.verify_task(self.cfg, task, {})
        self.assertTrue(gate.ok, gate.reasons)
        self.assertIn("out.md", gate.changed)

    def test_expected_deliverable_required(self) -> None:
        task = self._task(["work/report.md"])
        (self.cfg.logs_dir / "p01.log").write_text("x" * 500, encoding="utf-8")
        (self.cfg.work_dir / "other.md").write_text("x", encoding="utf-8")
        gate = at.verify_task(self.cfg, task, {})
        self.assertFalse(gate.ok)
        self.assertTrue(any("report.md" in r for r in gate.reasons))

    def test_expected_glob_satisfied(self) -> None:
        task = self._task(["work/images/*.png"])
        (self.cfg.logs_dir / "p01.log").write_text("x" * 500, encoding="utf-8")
        (self.cfg.work_dir / "images").mkdir(parents=True)
        (self.cfg.work_dir / "images" / "variant_01.png").write_bytes(b"\x89PNG\r\n")
        gate = at.verify_task(self.cfg, task, {})
        self.assertTrue(gate.ok, gate.reasons)

    def test_accept_false_fails_with_complete_output_and_log(self) -> None:
        path = self.cfg.tasks_dir / "p02.md"
        path.write_text(
            "---\nid: p02\nexpects:\n  - work/result.txt\naccept: false\n---\n\n# Build\n",
            encoding="utf-8",
        )
        task = at.Task.from_file(path)
        (self.cfg.work_dir / "result.txt").write_text("real output\n", encoding="utf-8")
        (self.cfg.logs_dir / task.log_path_name).write_text("evidence\n" * 60, encoding="utf-8")

        gate = at.verify_task(self.cfg, task, {})

        self.assertFalse(gate.ok)
        self.assertTrue(any("accept failed (1): false" in r for r in gate.reasons), gate.reasons)
        log = (self.cfg.logs_dir / task.log_path_name).read_text(encoding="utf-8")
        self.assertIn("$ false", log)
        self.assertIn("exit 1", log)


class TestHelpers(unittest.TestCase):
    def test_parse_arguments_handles_fences_and_prose(self) -> None:
        self.assertEqual(at._parse_arguments('{"a": 1}'), {"a": 1})
        self.assertEqual(at._parse_arguments('```json\n{"a": 2}\n```'), {"a": 2})
        self.assertEqual(at._parse_arguments('sure: {"a": 3} done'), {"a": 3})
        self.assertEqual(at._parse_arguments(None), {})

    def test_multipart_body_shape(self) -> None:
        body, content_type = at._multipart(
            {"model": "img-1", "prompt": "a cat", "n": 2},
            [("image", "m.png", b"\x89PNG", "image/png")],
        )
        self.assertIn("multipart/form-data; boundary=", content_type)
        text = body.decode("utf-8", "replace")
        self.assertIn('name="model"', text)
        self.assertIn('filename="m.png"', text)
        self.assertIn("a cat", text)
        self.assertTrue(body.endswith(b"--\r\n"))

    def test_extract_images_from_various_shapes(self) -> None:
        b64 = base64.b64encode(b"fake").decode()
        cases = [
            {"data": [{"b64_json": b64}]},
            {"choices": [{"message": {"images": [{"image_url": {"url": f"data:image/png;base64,{b64}"}}]}}]},
            {"choices": [{"message": {"content": f"![img](https://example.com/a.png)"}}]},
            {"choices": [{"message": {"content": [{"type": "image_url", "image_url": {"url": "https://example.com/b.png"}}]}}]},
        ]
        for payload in cases:
            found = at._extract_images(payload)
            self.assertTrue(found, payload)

    def test_text_of_flattens_parts(self) -> None:
        self.assertEqual(at._text_of("hi"), "hi")
        self.assertEqual(at._text_of([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]), "a\nb")

    def test_natural_key(self) -> None:
        names = ["p10.md", "p2.md", "p1.md"]
        self.assertEqual(sorted(names, key=lambda n: at.natural_key(Path(n))), ["p1.md", "p2.md", "p10.md"])

    def test_load_dotenv_does_not_override_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('AT_TEST_A="quoted value"\nAT_TEST_B=bare # comment\n', encoding="utf-8")
            os.environ.pop("AT_TEST_A", None)
            os.environ.pop("AT_TEST_B", None)
            os.environ["AT_TEST_B"] = "from-env"
            try:
                at.load_dotenv(path)
                self.assertEqual(os.environ["AT_TEST_A"], "quoted value")
                self.assertEqual(os.environ["AT_TEST_B"], "from-env")
            finally:
                os.environ.pop("AT_TEST_A", None)
                os.environ.pop("AT_TEST_B", None)


class TestSimulatedWorkflow(TempProject):
    def _project(self) -> None:
        (self.root / "manager.md").write_text("# manager\n", encoding="utf-8")
        (self.root / "worker.md").write_text("# worker\n", encoding="utf-8")
        for name, title, expects in (
            ("p01", "First", "work/one.md"),
            ("p02", "Second", "work/images/*.png"),
        ):
            (self.cfg.tasks_dir / f"{name}.md").write_text(
                f"---\nid: {name}\ntitle: {title}\nexpects:\n  - {expects}\n---\n\n# {title}\n\nDo it.\n",
                encoding="utf-8",
            )

    def test_full_queue_runs_and_verifies(self) -> None:
        self._project()
        self.cfg.simulate = True
        reporter = at.Reporter(self.cfg.logs_dir, quiet=True)
        orchestrator = at.Orchestrator(self.cfg, reporter, at.ClientFactory(self.cfg, reporter))
        outcomes = orchestrator.run(at.discover_tasks(self.cfg))
        self.assertEqual([o.status for o in outcomes], ["done", "done"])
        self.assertTrue((self.cfg.logs_dir / "p01.log").is_file())
        self.assertTrue((self.cfg.logs_dir / "p02.log").is_file())
        self.assertTrue((self.cfg.work_dir / "one.md").is_file())
        self.assertTrue(list((self.cfg.work_dir / "images").glob("*.png")))

    def test_manager_pass_cannot_override_failed_accept(self) -> None:
        """A pass verdict cannot override accept: false with real output and log."""

        class PassOnlyManager:
            def __init__(self) -> None:
                self.turns = 0

            def chat(self, messages, tools=None, **kwargs):
                self.turns += 1
                if self.turns % 2 == 1:
                    return at.tool_call_message("send_task_to_worker", {"instructions": "go"})
                return at.tool_call_message(
                    "finish_task", {"verdict": "pass", "notes": "looks fine to me"}
                )

        class LazyWorker:
            def __init__(self, cfg: at.Config) -> None:
                self.cfg = cfg
                self.runs = 0

            def chat(self, messages, tools=None, **kwargs):
                self.runs += 1
                (self.cfg.work_dir / "result.txt").write_text("complete result\n", encoding="utf-8")
                (self.cfg.logs_dir / "p01.log").write_text(
                    "detailed work evidence\n" * 30, encoding="utf-8"
                )
                return at.tool_call_message(
                    "finish_task", {"summary": "result and log written", "status": "done"}
                )

        class Factory:
            def __init__(self, cfg: at.Config) -> None:
                self.cfg = cfg
                self.worker = LazyWorker(cfg)

            def __call__(self, role: str, task: at.Task):
                if role == "manager":
                    return PassOnlyManager()
                return self.worker

            def images(self):
                return at.ImageService(self.cfg.image, self.cfg.worker)

        (self.root / "manager.md").write_text("# manager\n", encoding="utf-8")
        (self.root / "worker.md").write_text("# worker\n", encoding="utf-8")
        (self.cfg.tasks_dir / "p01.md").write_text(
            "---\nid: p01\ntitle: Rejected by acceptance\n"
            "expects:\n  - work/result.txt\naccept: false\n---\n\n# Acceptance check\n",
            encoding="utf-8",
        )
        factory = Factory(self.cfg)
        reporter = at.Reporter(self.cfg.logs_dir, quiet=True)
        orchestrator = at.Orchestrator(self.cfg, reporter, factory)
        outcomes = orchestrator.run(at.discover_tasks(self.cfg))

        self.assertEqual(outcomes[0].status, "failed")
        self.assertEqual(outcomes[0].attempts, self.cfg.max_task_attempts)
        self.assertIn("accept failed (1): false", outcomes[0].notes)
        self.assertTrue((self.cfg.work_dir / "result.txt").is_file())
        self.assertIn("$ false", (self.cfg.logs_dir / "p01.log").read_text(encoding="utf-8"))
        self.assertEqual(factory.worker.runs, self.cfg.max_task_attempts)


class TestHistoryTrimming(unittest.TestCase):
    def _history(self) -> list[dict]:
        return [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "the task"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look at this"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 5000},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "ref/master.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "X" * 20000},
            {"role": "assistant", "content": "recent reasoning", "tool_calls": []},
        ]

    def test_small_history_is_untouched(self) -> None:
        history = self._history()
        before = json.dumps(history)
        at.trim_history(history, 10_000_000)
        self.assertEqual(json.dumps(history), before)

    def test_images_are_dropped_first(self) -> None:
        history = self._history()
        at.trim_history(history, 6000, keep_recent=1)
        parts = history[2]["content"]
        self.assertTrue(any("removed from history" in str(p) for p in parts))
        self.assertNotIn("image_url", json.dumps(parts))

    def test_old_tool_output_is_truncated_but_recent_turns_survive(self) -> None:
        history = self._history()
        at.trim_history(history, 6000, keep_recent=1)
        self.assertLess(len(history[4]["content"]), 1000)
        self.assertIn("trimmed", history[4]["content"])
        self.assertEqual(history[-1]["content"], "recent reasoning")

    def test_structure_preserved(self) -> None:
        history = self._history()
        at.trim_history(history, 2000, keep_recent=1)
        assistant = history[3]
        tool = history[4]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(tool["tool_call_id"], "call_1")
        self.assertEqual(history[0]["role"], "system")


class TestAttachmentDataUrl(TempProject):
    def test_returns_data_url(self) -> None:
        path = self.cfg.ref_dir / "tiny.png"
        path.write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
            )
        )
        url = at.attachment_data_url(path)
        self.assertTrue(url.startswith("data:image/"))
        self.assertIn("base64,", url)

    @unittest.skipUnless(
        __import__("importlib").util.find_spec("PIL") is not None,
        "Pillow not installed (optional; used for image downscaling)",
    )
    def test_large_image_is_downscaled(self) -> None:
        from PIL import Image

        path = self.cfg.ref_dir / "big.png"
        Image.new("RGB", (2600, 2600), (200, 30, 30)).save(path)
        raw = at.data_url(path)
        scaled = at.attachment_data_url(path, max_dim=512, quality=80)
        self.assertTrue(scaled.startswith("data:image/jpeg;base64,"))
        self.assertLess(len(scaled), len(raw))


if __name__ == "__main__":
    unittest.main(verbosity=2)
