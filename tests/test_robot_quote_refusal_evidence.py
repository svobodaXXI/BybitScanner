"""Regression: quote rejection retains its fail-closed result and records exact cause."""

import ast
import logging
from pathlib import Path
import unittest
from unittest.mock import patch

from robot_entry_limit import RobotEntryLimitError
from terminal.application.ikigai_box_first_grid import _box_reject


class QuoteRefusalEvidenceTests(unittest.TestCase):
    def test_both_reservation_handlers_keep_original_rejection_and_log_detail(self):
        source = Path(__file__).resolve().parents[1] / "terminal/application/robot_admission.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        handlers = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler)
            and isinstance(node.type, ast.Name)
            and node.type.id == "RobotEntryLimitError"
        ]
        self.assertEqual(len(handlers), 2)
        for handler in handlers:
            module = ast.fix_missing_locations(ast.Module(body=[
                ast.FunctionDef(name="invoke", args=ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]), body=[ast.Try(
                    body=[ast.Raise(exc=ast.Call(
                        func=ast.Name(id="RobotEntryLimitError", ctx=ast.Load()),
                        args=[ast.Constant(value="fresh executable two-sided book is not proven")],
                        keywords=[],
                    ), cause=None)],
                    handlers=[handler], orelse=[], finalbody=[],
                )], decorator_list=[])
            ], type_ignores=[]))
            rejection = []
            namespace = {
                "RobotEntryLimitError": RobotEntryLimitError,
                "_box_reject": _box_reject,
                "rejection": rejection,
                "logging": logging,
                "__name__": "terminal.application.robot_admission",
            }
            with patch.object(logging.getLogger("terminal.application.robot_admission"), "info") as info:
                exec(compile(module, str(source), "exec"), namespace)
                namespace["invoke"]()
            self.assertEqual(rejection, ["COMMIT_RESERVATION_QUOTE_UNPROVEN"])
            info.assert_called_once()

            rejection.clear()
            class TypedError(RobotEntryLimitError):
                def __init__(self, *args):
                    super().__init__(*args, code="COMMIT_QUOTE_BOOK_UNAVAILABLE")

            namespace["RobotEntryLimitError"] = TypedError
            with patch.object(logging.getLogger("terminal.application.robot_admission"), "info"):
                namespace["invoke"]()
            self.assertEqual(rejection, ["COMMIT_QUOTE_BOOK_UNAVAILABLE"])
            self.assertIn("fresh executable two-sided book is not proven", info.call_args.args)


if __name__ == "__main__":
    unittest.main()
