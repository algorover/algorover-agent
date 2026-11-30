from __future__ import annotations

import os
from pathlib import Path
import subprocess


def require_publication_branches(repositories: dict[str, str], branch: str) -> None:
    subprocess.run(["git", "check-ref-format", f"refs/heads/{branch}"], check=True)
    missing: list[str] = []
    for name, url in repositories.items():
        result = subprocess.run(
            ["git", "ls-remote", "--heads", url, f"refs/heads/{branch}"],
            check=True, text=True, stdout=subprocess.PIPE,
        )
        if not any(line.split(maxsplit=1)[1] == f"refs/heads/{branch}" for line in result.stdout.splitlines()):
            missing.append(f"{name}: {url}")
    if missing:
        raise SystemExit(
            f"publication branch refs/heads/{branch} is missing in:\n"
            + "\n".join(missing)
            + "\nCreate the intended branch in each repository, then rerun github-upload. No repositories were pushed."
        )


def commit_publication(repository: Path, message: str) -> None:
    subprocess.run(
        ["git", "commit", "--quiet", "-m", message],
        cwd=repository,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "algorover",
            "GIT_AUTHOR_EMAIL": "strategy_agent@algorover.ai",
            "GIT_COMMITTER_NAME": "algorover",
            "GIT_COMMITTER_EMAIL": "strategy_agent@algorover.ai",
        },
        check=True,
    )
