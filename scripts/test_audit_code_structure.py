from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from scripts import audit_code_structure as audit


class CodeStructureAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write(self, relative: str, content: str) -> PurePosixPath:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return PurePosixPath(relative)

    def test_audits_source_tests_scripts_and_dense_directories(self) -> None:
        paths = [
            self.write("src/large.py", "one\ntwo\nthree\n"),
            self.write("tests/test_large.ts", "one\ntwo\nthree\n"),
            self.write("scripts/release", "#!/bin/sh\necho release\n"),
            self.write("src/feature/one.py", "pass\n"),
            self.write("src/feature/two.py", "pass\n"),
            self.write("src/feature/three.py", "pass\n"),
        ]

        result = audit.audit_paths(
            self.root,
            paths,
            line_threshold=2,
            directory_file_threshold=2,
        )

        self.assertEqual(result.code_files, 6)
        self.assertEqual([item.path for item in result.large_files], ["src/large.py", "tests/test_large.ts"])
        self.assertEqual(
            [(item.path, item.direct_code_files) for item in result.dense_directories],
            [("src/feature", 3)],
        )

    def test_excludes_runtime_generated_data_and_non_code(self) -> None:
        paths = [
            self.write("strategies/demo/runs/1/debug.py", "one\ntwo\nthree\n"),
            self.write("catalog/generated.py", "one\ntwo\nthree\n"),
            self.write("tmp/report.py", "one\ntwo\nthree\n"),
            self.write("dist/app.js", "one\ntwo\nthree\n"),
            self.write("src/generated/client.ts", "one\ntwo\nthree\n"),
            self.write("node_modules/package/index.js", "one\ntwo\nthree\n"),
            self.write("vendor/library/module.rs", "one\ntwo\nthree\n"),
            self.write("data/results.csv", "one,two\n"),
            self.write("src/kept.py", "pass\n"),
        ]

        result = audit.audit_paths(self.root, paths, line_threshold=1, directory_file_threshold=1)

        self.assertEqual(result.code_files, 1)
        self.assertEqual(result.large_files, ())
        self.assertEqual(result.dense_directories, ())

    def test_json_output_and_findings_do_not_fail(self) -> None:
        source = self.write("src/module.rs", "one\ntwo\n")
        result = audit.audit_paths(
            self.root,
            [source],
            line_threshold=1,
            directory_file_threshold=1,
        )

        payload = json.loads(audit._as_json(result))
        self.assertEqual(payload["large_files"][0]["path"], str(source))
        with patch.object(audit, "repository_paths", return_value=(source,)), redirect_stdout(io.StringIO()):
            exit_code = audit.main(
                [
                    "--root",
                    str(self.root),
                    "--line-threshold",
                    "1",
                    "--directory-file-threshold",
                    "1",
                ]
            )
        self.assertEqual(exit_code, 0)

    def test_rejects_non_positive_attention_thresholds(self) -> None:
        with self.assertRaisesRegex(ValueError, "positive"):
            audit.audit_paths(self.root, [], line_threshold=0)


if __name__ == "__main__":
    unittest.main()
