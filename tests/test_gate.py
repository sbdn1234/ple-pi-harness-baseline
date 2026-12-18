"""gate.py と harness のウォッチドッグ判定の単体テスト。"""
import asyncio
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import gate


class GateLocalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "input.csv").write_text("a,b\n1,2\n")
        self.before = gate.snapshot(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_change_fails(self):
        result = gate.check_gate(self.root, self.before, "Write report.md")
        self.assertFalse(result.ok)

    def test_good_deliverable_passes(self):
        (self.root / "report.md").write_text("# Report\n\nDone.\n")
        result = gate.check_gate(
            self.root, self.before, "Save the report as report.md."
        )
        self.assertTrue(result.ok, result.problems)

    def test_placeholder_and_empty_fail(self):
        (self.root / "report.md").write_text("# Report\n\nTODO: fill in\n")
        (self.root / "data.csv").write_text("")
        result = gate.check_gate(self.root, self.before)
        self.assertFalse(result.ok)
        self.assertTrue(any("placeholder" in p for p in result.problems))
        self.assertTrue(any("empty" in p for p in result.problems))

    def test_broken_json_and_python_fail(self):
        (self.root / "out.json").write_text('{"a": NaN}')
        (self.root / "sol.py").write_text("def f(:\n")
        result = gate.check_gate(self.root, self.before)
        self.assertFalse(result.ok)
        self.assertTrue(any("JSON" in p for p in result.problems))
        self.assertTrue(any("Python" in p for p in result.problems))

    def test_ragged_csv_and_nan_fail(self):
        (self.root / "out.csv").write_text("a,b\n1,NaN\n2\n")
        result = gate.check_gate(self.root, self.before)
        self.assertFalse(result.ok)
        self.assertTrue(any("column count" in p for p in result.problems))
        self.assertTrue(any("non-finite" in p for p in result.problems))

    def test_expected_file_missing_fails(self):
        (self.root / "other.md").write_text("done\n")
        result = gate.check_gate(
            self.root, self.before, "Save your answer as answer.md."
        )
        self.assertFalse(result.ok)
        self.assertTrue(any("answer.md" in p for p in result.problems))

    def test_input_mention_is_not_expected(self):
        # 入力ファイルへの言及は出力指定として扱わない
        self.assertEqual(
            gate.expected_files("Read input.csv and analyse it."), []
        )


class GateDeliverablesTest(unittest.TestCase):
    def test_parse_snapshot_output(self):
        parsed = gate.parse_snapshot_output(
            "12\t1700000000.5\t./report.md\n3\t1700000001.0\t./sub/data.csv\n"
            "garbage line\n"
        )
        self.assertEqual(parsed["report.md"], (12, "1700000000.5"))
        self.assertEqual(parsed["sub/data.csv"], (3, "1700000001.0"))

    def test_check_deliverables(self):
        before = {"input.csv": (8, "1")}
        after = {"input.csv": (8, "1"), "report.md": (10, "2")}
        ok = gate.check_deliverables(
            before, after, {"report.md": b"# Report\n"}, "Save as report.md."
        )
        self.assertTrue(ok.ok, ok.problems)
        bad = gate.check_deliverables(
            before, after, {"report.md": b"TBD\n"}, "Save as report.md."
        )
        self.assertFalse(bad.ok)

    def test_unfetched_content_is_warning_not_failure(self):
        before = {}
        after = {"report.md": (10, "2")}
        result = gate.check_deliverables(before, after, {"report.md": None})
        self.assertTrue(result.ok, result.problems)
        self.assertTrue(result.warnings)


class WatchdogTest(unittest.TestCase):
    def make_run(self):
        import harness

        class DummySession:
            final_message = ""

            async def log(self, _msg):
                pass

            async def usage(self, *_args, **_kwargs):
                pass

        return harness.Run(DummySession(), "model")

    def test_repeat_loop_detected(self):
        run = self.make_run()
        event = {
            "type": "tool_execution_start",
            "toolName": "bash",
            "args": {"command": "ls"},
        }
        for _ in range(6):
            asyncio.run(run.on_event(dict(event)))
            asyncio.run(run.on_event({"type": "tool_execution_end"}))
        self.assertIn("loop", run.watchdog())

    def test_consecutive_errors_detected(self):
        run = self.make_run()
        for _ in range(8):
            asyncio.run(
                run.on_event({"type": "tool_execution_end", "isError": True})
            )
        self.assertIn("errors", run.watchdog())

    def test_stall_detected(self):
        run = self.make_run()
        run.last_event = time.monotonic() - 100000
        self.assertIn("stall", run.watchdog())

    def test_healthy_run_passes(self):
        run = self.make_run()
        self.assertIsNone(run.watchdog())


if __name__ == "__main__":
    unittest.main()
