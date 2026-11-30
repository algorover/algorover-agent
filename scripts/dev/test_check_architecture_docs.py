from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.dev import check_architecture_docs as checker

REAL_FILE = "host/composition.py"


class ArchitectureDocsTests(unittest.TestCase):
    def make_docs(self, files: dict[str, str]) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "docs" / "architecture"
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return root

    def refs_errors(self, text: str) -> list[str]:
        root = self.make_docs({"00-inventory.md": text})
        with mock.patch.object(checker, "DOCS", root), mock.patch.object(checker, "iter_docs", lambda: [root / "00-inventory.md"]):
            return [error.split(": ", 1)[1] for error in checker.check_refs()]

    def test_repository_is_clean(self) -> None:
        self.assertEqual(checker.check_refs() + checker.check_links() + checker.check_adrs() + checker.check_indexes(), [])

    def test_aliases_and_symbols_resolve(self) -> None:
        self.assertEqual(checker.resolve_path(REAL_FILE)[0], "apps/algorover-host/src/algorover_runtime_host/composition.py")
        self.assertEqual(self.refs_errors(f"`{REAL_FILE}::RuntimeHostComposition.start`、`::RunningRuntimeHost.close`\n"), [])

    def test_unknown_symbol_is_rejected(self) -> None:
        errors = self.refs_errors(f"`{REAL_FILE}::no_such_symbol`\n")
        self.assertTrue(errors and "no_such_symbol" in errors[0])

    def test_line_numbers_in_code_are_rejected(self) -> None:
        errors = self.refs_errors(f"`{REAL_FILE}:10`\n")
        self.assertTrue(errors and "uses a line number" in errors[0])

    def test_continuation_needs_path_on_same_line(self) -> None:
        errors = self.refs_errors(f"`{REAL_FILE}::RuntimeHostComposition`\n`::RunningRuntimeHost`\n")
        self.assertTrue(errors and "no preceding path" in errors[0])

    def test_ambiguous_suffix_is_rejected(self) -> None:
        errors = self.refs_errors("`runtime_operations.py::execute`\n")
        self.assertTrue(errors and "ambiguous" in errors[0])

    def test_host_port_is_not_a_reference(self) -> None:
        self.assertEqual(self.refs_errors("`127.0.0.1:18080`\n"), [])

    def test_python_decorators_belong_to_function(self) -> None:
        path = "python/algorover-live/src/algorover/packages/lock.py"
        start, _ = checker.symbols_for(path)["strategy_operation_lock"]
        self.assertEqual(checker.enclosing_symbol(path, start), "strategy_operation_lock")

    def test_duplicate_problem_id_is_rejected(self) -> None:
        root = self.make_docs({"05-problems.md": "## P1\n\n### P1-1 first\n\n### P1-1 again\n"})
        with mock.patch.object(checker, "DOCS", root):
            problems, errors = checker.problem_ids()
        self.assertEqual(problems, {"P1-1"})
        self.assertEqual(len(errors), 1)
        self.assertIn("duplicate P1-1", errors[0])

    def test_adr_requires_sections_status_and_index(self) -> None:
        files = {
            "05-problems.md": "### P1-1 problem\n",
            "adr/README.md": "no entries\n",
            "adr/0001-example.md": "# ADR 0001 Example\n\n- 状态：进行中\n- 解决：P9-9\n",
        }
        root = self.make_docs(files)
        with mock.patch.object(checker, "DOCS", root):
            errors = checker.check_adrs()
        self.assertTrue(any("status" in error for error in errors))
        self.assertTrue(any("missing section" in error for error in errors))
        self.assertTrue(any("ADR 0001 is not listed" in error for error in errors))

    def test_broken_relative_link_is_rejected(self) -> None:
        root = self.make_docs({"a.md": "[ok](b.md) [gone](missing.md) [web](https://example.com) `[code](nope.md)`\n", "b.md": "x\n"})
        with mock.patch.object(checker, "ROOT", root), mock.patch.object(checker, "linked_docs", return_value=[root / "a.md"]):
            errors = checker.check_links()
        self.assertEqual(len(errors), 1)
        self.assertIn("missing.md", errors[0])


if __name__ == "__main__":
    unittest.main()
