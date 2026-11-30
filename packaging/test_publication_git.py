from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from packaging.publication_git import commit_publication, require_publication_branches


ROOT = Path(__file__).resolve().parents[1]


class PublicationGitTests(unittest.TestCase):
    def test_branch_preflight_reports_every_missing_repository_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repositories: dict[str, str] = {}
            before: dict[str, str] = {}
            for name in ("hub", "live-openai", "live-claude"):
                repository = root / name
                subprocess.run(["git", "init", "--quiet", "-b", "dev" if name == "hub" else "main", str(repository)], check=True)
                shutil.copyfile(ROOT / "README.md", repository / "README.md")
                subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)
                commit_publication(repository, "deploy(plugin): 验证分支预检")
                repositories[name] = str(repository)
                before[name] = subprocess.check_output(["git", "show-ref"], cwd=repository, text=True)
            with self.assertRaises(SystemExit) as failure:
                require_publication_branches(repositories, "dev")
            self.assertIn("live-openai", str(failure.exception))
            self.assertIn("live-claude", str(failure.exception))
            self.assertIn("refs/heads/dev", str(failure.exception))
            for name, repository in repositories.items():
                self.assertEqual(subprocess.check_output(["git", "show-ref"], cwd=repository, text=True), before[name])
            require_publication_branches({"hub": repositories["hub"]}, "dev")
            with self.assertRaises(subprocess.CalledProcessError):
                require_publication_branches({"unavailable": str(root / "missing")}, "dev")

    def test_branch_preflight_rejects_empty_repositories_and_invalid_refs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "empty.git"
            subprocess.run(["git", "init", "--quiet", "--bare", str(repository)], check=True)
            with self.assertRaisesRegex(SystemExit, "empty"):
                require_publication_branches({"empty": str(repository)}, "dev")
            with self.assertRaises(subprocess.CalledProcessError):
                require_publication_branches({"empty": str(repository)}, "bad..branch")
            self.assertEqual(subprocess.check_output(["git", "ls-remote", str(repository)], text=True), "")

    def test_publication_identity_is_limited_to_the_commit_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            subprocess.run(["git", "init", "--quiet", "-b", "main", str(repository)], check=True)
            subprocess.run(["git", "config", "user.name", "Example Author"], cwd=repository, check=True)
            subprocess.run(["git", "config", "user.email", "strategy_agent@algorover.ai"], cwd=repository, check=True)
            config = repository / ".git/config"
            before_config = config.read_bytes()
            before_environment = os.environ.copy()
            shutil.copyfile(ROOT / "README.md", repository / "README.md")
            subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)

            commit_publication(repository, "deploy(plugin): 验证发布提交身份")

            identity = subprocess.check_output(
                ["git", "show", "-s", "--format=%an%n%ae%n%cn%n%ce", "HEAD"], cwd=repository, text=True,
            ).splitlines()
            self.assertEqual(identity, ["algorover", "strategy_agent@algorover.ai"] * 2)
            self.assertEqual(config.read_bytes(), before_config)
            self.assertEqual(os.environ, before_environment)

            shutil.copyfile(ROOT / "ARCHITECTURE.md", repository / "ARCHITECTURE.md")
            subprocess.run(["git", "add", "ARCHITECTURE.md"], cwd=repository, check=True)
            subprocess.run(["git", "commit", "--quiet", "-m", "验证普通提交身份"], cwd=repository, check=True)
            normal_identity = subprocess.check_output(
                ["git", "show", "-s", "--format=%an%n%ae%n%cn%n%ce", "HEAD"], cwd=repository, text=True,
            ).splitlines()
            self.assertEqual(normal_identity, ["Example Author", "strategy_agent@algorover.ai"] * 2)

    def test_inherited_author_and_committer_cannot_override_publication_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            subprocess.run(["git", "init", "--quiet", "-b", "main", str(repository)], check=True)
            shutil.copyfile(ROOT / "README.md", repository / "README.md")
            subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)
            environment = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Example Author",
                "GIT_AUTHOR_EMAIL": "author@example.com",
                "GIT_COMMITTER_NAME": "Example Author",
                "GIT_COMMITTER_EMAIL": "author@example.com",
            }
            from packaging import publication_git
            subprocess.run(
                [sys.executable, "-S", "-c", "from pathlib import Path; import sys; from publication_git import commit_publication; commit_publication(Path(sys.argv[1]), 'deploy(marketplace): 验证发布提交身份')", str(repository)],
                cwd=Path(publication_git.__file__).parent, env=environment, check=True,
            )
            identity = subprocess.check_output(
                ["git", "show", "-s", "--format=%an%n%ae%n%cn%n%ce", "HEAD"], cwd=repository, text=True,
            ).splitlines()
            self.assertEqual(identity, ["algorover", "strategy_agent@algorover.ai"] * 2)

    def test_commit_failure_is_reported_without_creating_a_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            subprocess.run(["git", "init", "--quiet", "-b", "main", str(repository)], check=True)
            before = (repository / ".git/config").read_bytes()
            with self.assertRaises(subprocess.CalledProcessError):
                commit_publication(repository, "deploy(plugin): 验证失败路径")
            result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=repository, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((repository / ".git/config").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
