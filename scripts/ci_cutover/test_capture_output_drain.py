"""Exercise the current Capture worker's drain without running the product."""
import ast
import io
from pathlib import Path
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/dispatch-capture.yml"
CAPACITY = 4 * 1024 * 1024


class CaptureOutputDrain(unittest.TestCase):
    def check_stream(self, stream, expected, failed=False):
        step = WORKFLOW.read_text(encoding="utf-8").partition("        id: observed_tests\n")[2]
        code = step.partition("        run: |\n")[2].partition("\n      - ")[0]
        # Compile the real drain function only, not the surrounding pytest launch.
        nodes = [n for n in ast.parse(textwrap.dedent(code)).body
                 if isinstance(n, ast.FunctionDef) and n.name == "drain"]
        self.assertEqual(len(nodes), 1)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            event = threading.Event()
            context = dict(root=root, limit=CAPACITY, worker=SimpleNamespace(stdout=stream),
                           time=time, drain_failed=event)
            exec(compile(ast.Module(body=nodes, type_ignores=[]), str(WORKFLOW), "exec"), context)
            context["drain"]()
            self.assertEqual(event.is_set(), failed)
            self.assertEqual((root / "observed-output.log").read_bytes(), expected)
            self.assertFalse((root / "observed-output.staging").exists())

    def test_long_stream_keeps_only_tail(self):
        raw = bytes(range(256)) * (CAPACITY // 256) + b"suffix" * 200000
        self.check_stream(io.BytesIO(raw), raw[-CAPACITY:])

    def test_empty_stream(self):
        self.check_stream(io.BytesIO(), b"")

    def test_interrupted_stream_keeps_partial_output_and_signals_failure(self):
        stream = Mock()
        stream.read1.side_effect = [b"retained before failure", OSError("synthetic reader fault")]
        self.check_stream(stream, b"retained before failure", failed=True)
